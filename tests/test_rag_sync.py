import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from leai.ai.async_gateway_client import AsyncGatewayClient
from leai.cli import app
from leai.config import LeaiConfig
from leai.models import CodeObjectMeta, SchemaMetadata, TableMeta
from leai.rag_sync import (
    RagManifest,
    RawObjectItem,
    build_documents_for_raw_object,
    collect_raw_objects,
    extract_text_from_raw_bytes,
    keys_from_schema_metadata,
    sync_objects_to_rag,
)
from tests.test_async_gateway_client import _DummyHTTPResponse, _make_http_error


class TestGatewayExtractAndRagMethods(unittest.TestCase):
    def test_extract_bytes_sync_and_413_fallback_async(self):
        client = AsyncGatewayClient(
            api_key="tok",
            model="gemma-4-e4b-it",
            base_url="https://gw.test/v1/ai-platform",
            poll_interval=0.2,
        )
        calls = []

        def fake_urlopen(req, timeout=None, context=None):
            calls.append((req.get_method(), req.full_url))
            if req.full_url.endswith("/extraction/sync"):
                if len(calls) == 1:
                    return _DummyHTTPResponse({"request_id": "ext-1", "filename": "a.txt", "pages": [{"page": 1, "text": "hello"}]})
                raise _make_http_error(413, {"error": {"code": "payload_too_large", "message": "Use async"}})
            if req.full_url.endswith("/extraction/async"):
                return _DummyHTTPResponse({"request_id": "ext-2", "status": "queued"}, status=202)
            if req.full_url.endswith("/extraction/results/ext-2"):
                return _DummyHTTPResponse(
                    {
                        "request_id": "ext-2",
                        "status": "success",
                        "resultado": {"request_id": "ext-2", "filename": "b.txt", "pages": [{"page": 1, "text": "world"}]},
                    }
                )
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        with patch("urllib.request.urlopen", side_effect=fake_urlopen), patch("time.sleep", return_value=None):
            c1_sync = client.extract_bytes(b"hello", "a.txt")
            c1_async = client.extract_bytes(b"world", "b.txt")

        self.assertEqual(c1_sync["request_id"], "ext-1")
        self.assertEqual(c1_async["request_id"], "ext-2")

    def test_rag_index_list_search_delete(self):
        client = AsyncGatewayClient(api_key="tok", base_url="https://gw.test/v1/ai-platform")

        def fake_urlopen(req, timeout=None, context=None):
            if req.full_url.endswith("/rag/indexar"):
                return _DummyHTTPResponse({"request_id": "r1", "arquivo": "a.txt", "trechos": 2, "alcance": "orgao"})
            if "/rag/documentos?" in req.full_url:
                if "apos=p2" in req.full_url:
                    return _DummyHTTPResponse({"documentos": [{"request_id": "r2", "arquivo": "b.txt"}], "proximo": None})
                return _DummyHTTPResponse({"documentos": [{"request_id": "r1", "arquivo": "a.txt"}], "proximo": "p2"})
            if req.full_url.endswith("/rag/buscar"):
                return _DummyHTTPResponse(
                    {"acervo": "ac", "alcance": "aplicacao", "total": 1, "trechos": [{"conteudo": "x", "score": 0.9}]}
                )
            if req.full_url.endswith("/rag/documentos/r1") and req.get_method() == "DELETE":
                return _DummyHTTPResponse({"request_id": "r1", "trechos_removidos": 2})
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            idx_res = client.rag_index({"request_id": "r1"})
            all_docs = client.rag_list_all()
            search_res = client.rag_search("vigencia", top_k=3)
            del_res = client.rag_delete("r1")

        self.assertEqual(idx_res["trechos"], 2)
        self.assertEqual([d["request_id"] for d in all_docs], ["r1", "r2"])
        self.assertEqual(search_res["total"], 1)
        self.assertEqual(del_res["trechos_removidos"], 2)


class TestRagSyncEngine(unittest.TestCase):
    def test_extract_text_from_raw_bytes(self):
        self.assertEqual(
            extract_text_from_raw_bytes(json.dumps({"name": "P1", "source": "CREATE PROCEDURE P1 AS NULL;"}).encode()),
            "CREATE PROCEDURE P1 AS NULL;",
        )
        table_json = json.dumps({"name": "EMP", "columns": [{"name": "ID"}]}).encode()
        self.assertIn('"EMP"', extract_text_from_raw_bytes(table_json) or "")
        self.assertIsNone(extract_text_from_raw_bytes(b"\xff\xfe\x00"))
        self.assertIsNone(extract_text_from_raw_bytes(b"   "))

    def test_full_incremental_delta_and_retry(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            raw_dir = root / "raw"
            (raw_dir / "HR" / "tables").mkdir(parents=True)
            (raw_dir / "HR" / "procedures").mkdir(parents=True)
            (raw_dir / "HR" / "tables" / "EMP.json").write_text('{"name":"EMP","columns":[]}', encoding="utf-8")
            (raw_dir / "HR" / "procedures" / "PRC_A.json").write_text('{"name":"PRC_A","source":"BEGIN NULL; END;"}', encoding="utf-8")
            # Internal manifest file should be ignored by collector
            (raw_dir / "HR" / "_manifest.json").write_text("{}", encoding="utf-8")

            cfg = LeaiConfig.model_validate(
                {
                    "schemas": ["HR"],
                    "rawPath": str(raw_dir),
                    "annotationsPath": str(root / "annotations"),
                    "docPath": str(root / "docs"),
                    "updates_log_path": str(root / "logs"),
                    "rag": {"manifest_path": str(root / ".leai" / "rag_manifest.json"), "workers": 1},
                }
            )

            items = collect_raw_objects(cfg)
            self.assertEqual([i.key for i in items], ["HR/procedures/PRC_A.json", "HR/tables/EMP.json"])

            client = AsyncGatewayClient(api_key="tok", base_url="https://gw.test/v1/ai-platform")
            deleted_ids = []
            counter = 0

            def fake_extract(content, filename, mime_type="text/plain", force_async=False):
                nonlocal counter
                counter += 1
                return {"request_id": f"rid-{counter}", "filename": filename, "pages": [{"page": 1, "text": content.decode()}]}

            def fake_delete(rid):
                deleted_ids.append(rid)
                return {"request_id": rid, "trechos_removidos": 1}

            def fake_index(c1):
                return {"request_id": c1["request_id"], "arquivo": c1["filename"], "trechos": 1, "alcance": "orgao"}

            with (
                patch.object(client, "extract_bytes", side_effect=fake_extract),
                patch.object(client, "rag_delete", side_effect=fake_delete),
                patch.object(client, "rag_index", side_effect=fake_index),
            ):
                # 1. Full load
                stats1 = sync_objects_to_rag(cfg, client)
                self.assertEqual(stats1.indexed, 2)
                self.assertEqual(deleted_ids, [])

                # 2. Incremental load with no changes -> skips everything
                stats2 = sync_objects_to_rag(cfg, client)
                self.assertEqual(stats2.skipped, 2)
                self.assertEqual(stats2.indexed, 0)

                # 3. Modify only EMP.json and filter by delta keys (simulating leai update --rag)
                (raw_dir / "HR" / "tables" / "EMP.json").write_text('{"name":"EMP","columns":[{"name":"ID"}]}', encoding="utf-8")
                delta_meta = SchemaMetadata(
                    schema_name="HR",
                    tables=[TableMeta(name="EMP", schema_name="HR")],
                    code_objects=[CodeObjectMeta(name="PRC_A", object_type="PROCEDURE", schema_name="HR")],
                )
                delta_keys = keys_from_schema_metadata(delta_meta, multi_schema=True)
                self.assertIn("HR/tables/EMP.json", delta_keys)
                self.assertIn("HR/procedures/PRC_A.json", delta_keys)

                stats3 = sync_objects_to_rag(cfg, client, keys_filter=delta_keys)
                self.assertEqual(stats3.indexed, 1)
                self.assertEqual(len(deleted_ids), 1)

                manifest = RagManifest.load(cfg.rag.manifest_path)
                self.assertEqual(manifest.summary()["indexado"], 2)


class TestRagCliCommands(unittest.TestCase):
    def test_cli_rag_dry_run_and_status(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            raw_dir = root / "raw" / "HR" / "tables"
            raw_dir.mkdir(parents=True)
            (raw_dir / "EMP.json").write_text('{"name":"EMP"}', encoding="utf-8")

            cfg_file = root / "leai.yml"
            cfg_file.write_text(
                f"""
schemas:
  - HR
rawPath: "{raw_dir.parent.parent.as_posix()}"
annotationsPath: "{(root / "ann").as_posix()}"
docPath: "{(root / "docs").as_posix()}"
ai:
  default_provider: "gateway"
  providers:
    gateway:
      protocol: "async_gateway"
      base_url: "https://gw.test/v1/ai-platform"
      api_key: "tok"
      model: "gemma-4-e4b-it"
rag:
  manifest_path: "{(root / ".leai" / "rag_manifest.json").as_posix()}"
""",
                encoding="utf-8",
            )

            runner = CliRunner()
            res_dry = runner.invoke(app, ["rag", "sync", "-c", str(cfg_file), "--dry-run"])
            self.assertEqual(res_dry.exit_code, 0, res_dry.output)
            self.assertIn("Dry-run: 1", res_dry.output)

            res_status = runner.invoke(app, ["rag", "status", "-c", str(cfg_file)])
            self.assertEqual(res_status.exit_code, 0, res_status.output)
            self.assertIn("RAG Checkpoint Status", res_status.output)


class TestRagSemanticImprovements(unittest.TestCase):
    def test_table_renders_readable_markdown_with_annotations_and_reindexes_on_yaml_edit(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            raw_dir = root / "raw" / "HR" / "tables"
            ann_dir = root / "annotations" / "HR" / "tables"
            raw_dir.mkdir(parents=True)
            ann_dir.mkdir(parents=True)

            table_payload = {
                "name": "FUNCIONARIOS",
                "comment": "Cadastro de servidores",
                "primary_keys": ["ID_FUNC"],
                "foreign_keys": [{"name": "FK_CARGO", "column": "ID_CARGO", "referenced_table": "CARGOS"}],
                "columns": [
                    {"name": "ID_FUNC", "data_type": "NUMBER", "nullable": False, "comment": None},
                    {"name": "DT_VACANCIA", "data_type": "DATE", "nullable": True, "comment": "Data de desligamento"},
                ],
            }
            (raw_dir / "FUNCIONARIOS.json").write_text(json.dumps(table_payload), encoding="utf-8")
            (ann_dir / "FUNCIONARIOS.yml").write_text(
                "description: Tabela principal de servidores ativos.\nbusiness_rules:\n  - Servidor ativo possui DT_VACANCIA nula.\ncolumns:\n  DT_VACANCIA: Data de vacancia do servidor.\n",
                encoding="utf-8",
            )

            # Sequence should be ignored by default rag.object_types
            seq_dir = root / "raw" / "HR" / "sequences"
            seq_dir.mkdir(parents=True)
            (seq_dir / "SEQ_FUNC.json").write_text('{"name":"SEQ_FUNC"}', encoding="utf-8")

            cfg = LeaiConfig.model_validate(
                {
                    "schemas": ["HR"],
                    "rawPath": str(root / "raw"),
                    "annotationsPath": str(root / "annotations"),
                    "docPath": str(root / "docs"),
                    "updates_log_path": str(root / "logs"),
                    "rag": {"manifest_path": str(root / ".leai" / "rag_manifest.json"), "workers": 1},
                }
            )

            captured_texts = []
            client = AsyncGatewayClient(api_key="tok", base_url="https://gw.test/v1/ai-platform")
            counter = 0

            def fake_extract(content, filename, mime_type="text/plain", force_async=False):
                nonlocal counter
                counter += 1
                captured_texts.append((filename, mime_type, content.decode("utf-8")))
                return {"request_id": f"rid-{counter}", "filename": filename, "pages": [{"page": 1, "text": content.decode("utf-8")}]}

            with (
                patch.object(client, "extract_bytes", side_effect=fake_extract),
                patch.object(client, "rag_delete", return_value={"trechos_removidos": 1}),
                patch.object(
                    client, "rag_index", side_effect=lambda c1: {"request_id": c1["request_id"], "trechos": 1, "alcance": "orgao"}
                ),
            ):
                stats1 = sync_objects_to_rag(cfg, client)
                self.assertEqual(stats1.cataloged, 1)  # Sequence ignored by default filter
                self.assertEqual(stats1.indexed, 1)

                fname, mime, body = captured_texts[0]
                self.assertTrue(fname.endswith(".md"))
                self.assertEqual(mime, "text/markdown")
                self.assertIn("# TABELA: HR.FUNCIONARIOS", body)
                self.assertIn("Tabela principal de servidores ativos.", body)
                self.assertIn("DT_VACANCIA (DATE, NULL): Data de vacancia do servidor.", body)
                self.assertNotIn('"nullable":', body)

                # Edit only YAML annotation -> triggers incremental re-index
                (ann_dir / "FUNCIONARIOS.yml").write_text(
                    "description: Tabela principal atualizada.\n",
                    encoding="utf-8",
                )
                stats2 = sync_objects_to_rag(cfg, client)
                self.assertEqual(stats2.indexed, 1)

                # Explicit -t sequences includes sequences
                stats_seq = sync_objects_to_rag(cfg, client, object_types_filter=["sequences"])
                self.assertEqual(stats_seq.cataloged, 1)
                self.assertEqual(stats_seq.indexed, 1)

    def test_large_package_splits_by_subprogram_and_cleans_orphans(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            pkg_dir = root / "raw" / "HR" / "packages"
            pkg_dir.mkdir(parents=True)

            big_body_1 = "  PROCEDURE P_UM IS BEGIN " + ("NULL; " * 20) + "END P_UM;\n"
            big_body_2 = "  PROCEDURE P_DOIS IS BEGIN " + ("NULL; " * 20) + "END P_DOIS;\n"
            pkg_src = f"CREATE OR REPLACE PACKAGE BODY PKG_BIG AS\n{big_body_1}{big_body_2}END PKG_BIG;"

            (pkg_dir / "PKG_BIG.json").write_text(
                json.dumps(
                    {
                        "name": "PKG_BIG",
                        "object_type": "PACKAGE",
                        "subprograms": [{"name": "P_UM"}, {"name": "P_DOIS"}],
                        "source": pkg_src,
                    }
                ),
                encoding="utf-8",
            )

            cfg = LeaiConfig.model_validate(
                {
                    "schemas": ["HR"],
                    "rawPath": str(root / "raw"),
                    "annotationsPath": str(root / "annotations"),
                    "docPath": str(root / "docs"),
                    "updates_log_path": str(root / "logs"),
                    "rag": {
                        "manifest_path": str(root / ".leai" / "rag_manifest.json"),
                        "workers": 1,
                        "package_split_threshold": 100,
                    },
                }
            )

            docs = build_documents_for_raw_object(
                cfg,
                RawObjectItem(key="HR/packages/PKG_BIG.json", reader=lambda: (pkg_dir / "PKG_BIG.json").read_bytes()),
                (pkg_dir / "PKG_BIG.json").read_bytes(),
            )
            self.assertEqual(len(docs), 3)
            self.assertEqual(
                [d.doc_key for d in docs],
                ["HR/packages/PKG_BIG.json#__overview__", "HR/packages/PKG_BIG.json#P_UM", "HR/packages/PKG_BIG.json#P_DOIS"],
            )

            client = AsyncGatewayClient(api_key="tok", base_url="https://gw.test/v1/ai-platform")
            deleted_ids = []
            counter = 0

            def fake_extract(content, filename, mime_type="text/plain", force_async=False):
                nonlocal counter
                counter += 1
                return {"request_id": f"pkg-rid-{counter}", "filename": filename, "pages": [{"page": 1, "text": "x"}]}

            with (
                patch.object(client, "extract_bytes", side_effect=fake_extract),
                patch.object(client, "rag_delete", side_effect=lambda rid: deleted_ids.append(rid) or {"trechos_removidos": 1}),
                patch.object(
                    client, "rag_index", side_effect=lambda c1: {"request_id": c1["request_id"], "trechos": 1, "alcance": "orgao"}
                ),
            ):
                stats1 = sync_objects_to_rag(cfg, client)
                self.assertEqual(stats1.indexed, 3)

                # Remove P_DOIS from package -> orphan entry must be deleted from RAG & manifest
                pkg_src_v2 = f"CREATE OR REPLACE PACKAGE BODY PKG_BIG AS\n{big_body_1}END PKG_BIG;"
                (pkg_dir / "PKG_BIG.json").write_text(
                    json.dumps(
                        {
                            "name": "PKG_BIG",
                            "object_type": "PACKAGE",
                            "subprograms": [{"name": "P_UM"}],
                            "source": pkg_src_v2,
                        }
                    ),
                    encoding="utf-8",
                )
                stats2 = sync_objects_to_rag(cfg, client)
                self.assertEqual(stats2.indexed, 1)  # Only __overview__ changed; P_UM unchanged; P_DOIS orphan deleted
                self.assertGreaterEqual(len(deleted_ids), 2)

                manifest = RagManifest.load(cfg.rag.manifest_path)
                self.assertIsNone(manifest.get("HR/packages/PKG_BIG.json#P_DOIS"))

    def test_fail_fast_aborts_immediately_on_403_scope_error(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            raw_dir = root / "raw" / "HR" / "tables"
            raw_dir.mkdir(parents=True)
            for i in range(5):
                (raw_dir / f"T_{i}.json").write_text(f'{{"name":"T_{i}"}}', encoding="utf-8")

            cfg = LeaiConfig.model_validate(
                {
                    "schemas": ["HR"],
                    "rawPath": str(root / "raw"),
                    "annotationsPath": str(root / "annotations"),
                    "docPath": str(root / "docs"),
                    "updates_log_path": str(root / "logs"),
                    "rag": {"manifest_path": str(root / ".leai" / "rag_manifest.json"), "workers": 1},
                }
            )
            client = AsyncGatewayClient(api_key="tok", base_url="https://gw.test/v1/ai-platform")
            calls = 0

            def fail_403(*args, **kwargs):
                nonlocal calls
                calls += 1
                raise _make_http_error(403, {"error": {"code": "forbidden", "message": "Token sem o escopo exigido: extract."}})

            with patch("urllib.request.urlopen", side_effect=fail_403):
                stats = sync_objects_to_rag(cfg, client)

            self.assertEqual(calls, 1)
            self.assertEqual(stats.errors, 1)
            self.assertIsNotNone(stats.fatal_error)
            self.assertIn("extract", stats.fatal_error or "")
