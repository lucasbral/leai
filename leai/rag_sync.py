from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from leai.ai.async_gateway_client import AsyncGatewayClient, GatewayAPIError
from leai.annotations import load_annotation
from leai.compression import extract_package_skeleton, extract_subprogram_block, minify_plsql_source
from leai.config import LeaiConfig
from leai.models import ObjectAnnotation, SchemaMetadata

RAG_MANIFEST_S3_KEY = "rag/rag_manifest.json"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def compute_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def extract_text_from_raw_bytes(raw_bytes: bytes) -> str | None:
    """Decodes RAW object bytes as UTF-8, extracting PL/SQL 'source' when present."""
    try:
        content = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None

    try:
        parsed = json.loads(content)
        if isinstance(parsed, dict) and isinstance(parsed.get("source"), str):
            src = parsed["source"].strip()
            if src:
                return src
    except (json.JSONDecodeError, TypeError):
        pass

    stripped = content.strip()
    return stripped if stripped else None


@dataclass
class RawObjectItem:
    key: str
    reader: Callable[[], bytes]


@dataclass
class RagDocument:
    doc_key: str
    parent_key: str
    text: str
    filename: str
    mime_type: str = "text/plain"


@dataclass
class RagSyncStats:
    cataloged: int = 0
    pending: int = 0
    indexed: int = 0
    skipped: int = 0
    ignored: int = 0
    errors: int = 0
    dry_run: int = 0
    interrupted: bool = False
    fatal_error: str | None = None
    error_samples: list[tuple[str, str]] = field(default_factory=list)


class RagManifest:
    """Thread-safe JSON checkpoint manifest for full and incremental RAG sync."""

    def __init__(self, entries: dict[str, dict[str, Any]] | None = None):
        self._lock = threading.Lock()
        self.entries: dict[str, dict[str, Any]] = dict(entries) if entries else {}

    @classmethod
    def load(cls, path: Path, storage: Any = None) -> RagManifest:
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("entries"), dict):
                    return cls(data["entries"])
            except Exception:
                pass

        if storage is not None:
            try:
                resp = storage.client.get_object(Bucket=storage.config.bucket, Key=RAG_MANIFEST_S3_KEY)
                data = json.loads(resp["Body"].read().decode("utf-8"))
                if isinstance(data, dict) and isinstance(data.get("entries"), dict):
                    return cls(data["entries"])
            except Exception:
                pass

        return cls()

    def save(self, path: Path, storage: Any = None) -> None:
        with self._lock:
            payload = {
                "version": 1,
                "updated_at": _utc_now_iso(),
                "entries": self.entries,
            }
            raw_json = json.dumps(payload, indent=2, ensure_ascii=False)

        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(".json.tmp")
        tmp_path.write_text(raw_json, encoding="utf-8")
        os.replace(tmp_path, path)

        if storage is not None:
            try:
                storage.ensure_bucket_exists()
                storage.client.put_object(
                    Bucket=storage.config.bucket,
                    Key=RAG_MANIFEST_S3_KEY,
                    Body=raw_json.encode("utf-8"),
                    ContentType="application/json",
                )
            except Exception:
                pass

    def get(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self.entries.get(key)
            return dict(entry) if entry else None

    def find_related_keys(self, parent_key: str) -> list[str]:
        """Returns manifest keys matching parent_key or parent_key#<subpart>."""
        prefix = f"{parent_key}#"
        with self._lock:
            return [k for k in self.entries if k == parent_key or k.startswith(prefix)]

    def set_entry(
        self,
        key: str,
        *,
        sha256: str,
        status: str,
        request_id: str | None = None,
        trechos: int | None = None,
        alcance: str | None = None,
        error: str | None = None,
    ) -> None:
        with self._lock:
            self.entries[key] = {
                "sha256": sha256,
                "request_id": request_id,
                "trechos": trechos,
                "alcance": alcance,
                "status": status,
                "error": error,
                "updated_at": _utc_now_iso(),
            }

    def remove_entry(self, key: str) -> None:
        with self._lock:
            self.entries.pop(key, None)

    def remove_by_request_id(self, request_id: str) -> None:
        with self._lock:
            to_del = [k for k, v in self.entries.items() if v.get("request_id") == request_id]
            for k in to_del:
                del self.entries[k]

    def summary(self) -> dict[str, int]:
        with self._lock:
            counts = {"total": len(self.entries), "indexado": 0, "ignorado": 0, "erro": 0}
            for entry in self.entries.values():
                st = entry.get("status", "")
                if st in counts:
                    counts[st] += 1
            return counts


def _parse_key_parts(rel_key: str) -> tuple[str, str, str]:
    parts = rel_key.split("/")
    if len(parts) >= 3:
        schema_name = parts[0].upper()
        category = parts[1].lower()
        obj_name = Path(parts[-1]).stem
    elif len(parts) == 2:
        schema_name = ""
        category = parts[0].lower()
        obj_name = Path(parts[-1]).stem
    else:
        schema_name = ""
        category = ""
        obj_name = Path(rel_key).stem
    return schema_name, category, obj_name


def _annotation_folders_for_category(category: str) -> list[str]:
    if category == "tables":
        return ["tables"]
    if category == "views":
        return ["views"]
    if category == "mviews":
        return ["mviews", "views"]
    if category in ("packages", "procedures", "functions", "types"):
        return ["code_objects", category]
    if category == "triggers":
        return ["triggers", "code_objects"]
    return [category] if category else []


def _load_object_annotation(
    cfg: LeaiConfig,
    schema_name: str,
    category: str,
    obj_name: str,
    storage: Any = None,
    annotated_remote: set[tuple[str, str, str]] | None = None,
) -> ObjectAnnotation | None:
    if not getattr(cfg.rag, "include_annotations", True):
        return None
    folders = _annotation_folders_for_category(category)
    base_dir = (cfg.annotationsPath / schema_name) if schema_name else cfg.annotationsPath
    for folder in folders:
        ann_path = base_dir / folder / f"{obj_name}.yml"
        has_remote = storage is not None and (
            annotated_remote is None or (schema_name.upper(), folder.lower(), obj_name.upper()) in annotated_remote
        )
        if ann_path.exists() or has_remote:
            ann = load_annotation(
                ann_path,
                storage=storage if has_remote else None,
                schema_name=schema_name,
                obj_folder=folder,
                obj_name=obj_name,
            )
            if ann.description or ann.business_rules or ann.use_cases or ann.tags or ann.warnings or ann.columns:
                return ann
    return None


def _render_annotation_lines(ann: ObjectAnnotation | None) -> list[str]:
    if ann is None:
        return []
    lines: list[str] = []
    if ann.description and ann.description.strip():
        lines.append(f"Descrição: {ann.description.strip()}")
    if ann.tags:
        lines.append(f"Tags: {', '.join(ann.tags)}")
    if ann.business_rules:
        lines.append("\n## Regras de Negócio")
        lines.extend(f"- {rule}" for rule in ann.business_rules)
    if ann.use_cases:
        lines.append("\n## Casos de Uso")
        lines.extend(f"- {uc}" for uc in ann.use_cases)
    if ann.warnings:
        lines.append("\n## Alertas")
        lines.extend(f"- {w}" for w in ann.warnings)
    if ann.related_objects:
        lines.append(f"\nObjetos relacionados: {', '.join(ann.related_objects)}")
    return lines


def _render_table_or_view_document(
    data: dict[str, Any],
    schema_name: str,
    category: str,
    ann: ObjectAnnotation | None,
) -> str:
    obj_name = data.get("name") or "UNKNOWN"
    full_name = f"{schema_name}.{obj_name}" if schema_name else str(obj_name)
    label_map = {"tables": "TABELA", "views": "VIEW", "mviews": "MATERIALIZED VIEW"}
    label = label_map.get(category, category.upper())

    lines: list[str] = [f"# {label}: {full_name}"]
    lines.extend(_render_annotation_lines(ann))

    oracle_comment = (data.get("comment") or "").strip()
    if oracle_comment:
        lines.append(f"Comentário Oracle: {oracle_comment}")

    pks = data.get("primary_keys") or []
    fks = data.get("foreign_keys") or []
    uks = data.get("unique_keys") or []
    if pks or fks or uks:
        lines.append("\n## Chaves e Relacionamentos")
        if pks:
            lines.append(f"- Primary Key: {', '.join(str(k) for k in pks)}")
        for uk in uks:
            uk_cols = ", ".join(uk.get("columns") or []) if isinstance(uk, dict) else str(uk)
            lines.append(f"- Unique Key: {uk_cols}")
        for fk in fks:
            if isinstance(fk, dict):
                col = fk.get("column", "")
                ref = fk.get("referenced_table", "")
                fk_name = fk.get("name", "")
                lines.append(f"- Foreign Key: {col} -> {ref}" + (f" ({fk_name})" if fk_name else ""))

    columns = data.get("columns") or []
    if columns:
        lines.append("\n## Colunas")
        ann_cols = ann.columns if ann else {}
        for col in columns:
            if not isinstance(col, dict):
                continue
            c_name = col.get("name", "")
            c_type = col.get("data_type", "")
            nullable = "NULL" if col.get("nullable", True) else "NOT NULL"
            ann_desc = (ann_cols.get(c_name) or "").strip()
            raw_comm = (col.get("comment") or "").strip()

            desc_parts = []
            if ann_desc:
                desc_parts.append(ann_desc)
            if raw_comm and raw_comm != ann_desc:
                desc_parts.append(f"[Oracle: {raw_comm}]" if ann_desc else raw_comm)
            desc_str = f": {' '.join(desc_parts)}" if desc_parts else ""
            lines.append(f"- {c_name} ({c_type}, {nullable}){desc_str}")

    view_sql = (data.get("text") or data.get("sql") or "").strip()
    if view_sql:
        lines.append("\n## Definição SQL")
        lines.append(f"```sql\n{minify_plsql_source(view_sql)}\n```")

    return "\n".join(lines).strip()


def _extract_subprogram_names(data: dict[str, Any], source: str) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for sp in data.get("subprograms") or []:
        sp_name = sp.get("name") if isinstance(sp, dict) else str(sp)
        if sp_name:
            up = sp_name.strip().upper()
            if up not in seen:
                seen.add(up)
                names.append(up)
    if not names:
        for match in re.finditer(r"(?is)\b(?:PROCEDURE|FUNCTION)\s+([A-Za-z0-9_$#]+)\b", source):
            up = match.group(1).upper()
            if up not in seen:
                seen.add(up)
                names.append(up)
    return names


def build_documents_for_raw_object(
    cfg: LeaiConfig,
    item: RawObjectItem,
    raw_bytes: bytes,
    *,
    storage: Any = None,
    annotated_remote: set[tuple[str, str, str]] | None = None,
) -> list[RagDocument]:
    """Builds one or more semantically enriched RAG documents for a single RAW object."""
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return []

    if not raw_text.strip():
        return []

    schema_name, category, obj_name = _parse_key_parts(item.key)
    ann = _load_object_annotation(
        cfg,
        schema_name,
        category,
        obj_name,
        storage=storage,
        annotated_remote=annotated_remote,
    )

    parsed: Any = None
    try:
        parsed = json.loads(raw_text)
    except (json.JSONDecodeError, TypeError):
        parsed = None

    # 1. Tables, Views & Materialized Views -> clean readable Markdown
    if isinstance(parsed, dict) and category in ("tables", "views", "mviews"):
        rendered = _render_table_or_view_document(parsed, schema_name, category, ann)
        if not rendered:
            return []
        filename = item.key.replace("/", "__").removesuffix(".json") + ".md"
        return [
            RagDocument(
                doc_key=item.key,
                parent_key=item.key,
                text=rendered,
                filename=filename,
                mime_type="text/markdown",
            )
        ]

    # 2. Code Objects (Packages, Procedures, Functions, Triggers, Types)
    if isinstance(parsed, dict) and isinstance(parsed.get("source"), str) and parsed["source"].strip():
        minified = minify_plsql_source(parsed["source"])
        if not minified:
            return []

        obj_type = str(parsed.get("object_type") or category.rstrip("s")).upper()
        full_name = f"{schema_name}.{obj_name}" if schema_name else obj_name

        split_enabled = getattr(cfg.rag, "split_packages", True)
        split_threshold = getattr(cfg.rag, "package_split_threshold", 8000)

        if category == "packages" and split_enabled and len(minified) > split_threshold:
            subprogram_names = _extract_subprogram_names(parsed, minified)
            if subprogram_names:
                docs: list[RagDocument] = []
                # Overview / Skeleton document
                overview_lines = [f"# PACKAGE: {full_name}"]
                overview_lines.extend(_render_annotation_lines(ann))
                overview_lines.append("\n" + extract_package_skeleton(minified, max_signatures=100))
                base_fname = item.key.replace("/", "__").removesuffix(".json")
                docs.append(
                    RagDocument(
                        doc_key=f"{item.key}#__overview__",
                        parent_key=item.key,
                        text="\n".join(overview_lines).strip(),
                        filename=f"{base_fname}__overview.md",
                        mime_type="text/markdown",
                    )
                )

                # Individual subprogram documents
                for sp_name in subprogram_names:
                    sp_block = extract_subprogram_block(minified, sp_name)
                    if not sp_block:
                        continue
                    header = f"-- [SCHEMA: {schema_name or '-'} | PACKAGE: {obj_name} | SUBPROGRAM: {sp_name}]\n"
                    if ann and ann.description:
                        header += f"-- Context: {ann.description.strip().splitlines()[0][:200]}\n"
                    docs.append(
                        RagDocument(
                            doc_key=f"{item.key}#{sp_name}",
                            parent_key=item.key,
                            text=header + sp_block,
                            filename=f"{base_fname}__{sp_name}.txt",
                            mime_type="text/plain",
                        )
                    )
                if len(docs) > 1:
                    return docs

        # Single code object document
        header_lines = [f"-- [SCHEMA: {schema_name or '-'} | {obj_type}: {obj_name}]"]
        if ann and ann.description:
            header_lines.append(f"-- Description: {ann.description.strip()}")
        for rule in (ann.business_rules if ann else [])[:5]:
            header_lines.append(f"-- Rule: {rule}")
        text_body = "\n".join(header_lines) + "\n" + minified
        filename = item.key.replace("/", "__").removesuffix(".json") + ".txt"
        return [
            RagDocument(
                doc_key=item.key,
                parent_key=item.key,
                text=text_body,
                filename=filename,
                mime_type="text/plain",
            )
        ]

    # 3. Generic fallback (sequences, indexes, synonyms or plain text)
    fallback_text = extract_text_from_raw_bytes(raw_bytes)
    if not fallback_text:
        return []
    filename = item.key.replace("/", "__") + ".txt"
    return [
        RagDocument(
            doc_key=item.key,
            parent_key=item.key,
            text=fallback_text,
            filename=filename,
            mime_type="text/plain",
        )
    ]


def _matches_filters(
    rel_key: str,
    schemas_filter: set[str] | None,
    object_types_filter: set[str] | None,
) -> bool:
    parts = rel_key.split("/")
    if len(parts) < 2:
        return False
    filename = parts[-1]
    if filename.startswith("_") or not filename.endswith(".json"):
        return False

    if len(parts) >= 3:
        schema_part = parts[0].upper()
        category_part = parts[1].lower()
    else:
        schema_part = ""
        category_part = parts[0].lower()

    if schemas_filter and schema_part and schema_part not in schemas_filter:
        return False

    if object_types_filter:
        if category_part not in object_types_filter and category_part.rstrip("s") not in {t.rstrip("s") for t in object_types_filter}:
            return False

    return True


def collect_raw_objects(
    cfg: LeaiConfig,
    *,
    storage: Any = None,
    schemas_filter: list[str] | None = None,
    object_types_filter: list[str] | None = None,
) -> list[RawObjectItem]:
    """Collects granular RAW JSON objects from SeaweedFS S3 or local rawPath."""
    schemas_set = {s.strip().upper() for s in schemas_filter if s.strip()} if schemas_filter else None
    types_set = {t.strip().lower() for t in object_types_filter if t.strip()} if object_types_filter else None
    items: list[RawObjectItem] = []

    if storage is not None:
        prefix = storage.config.raw_prefix.strip("/")
        s3_prefix = f"{prefix}/" if prefix else ""
        paginator = storage.client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=storage.config.bucket, Prefix=s3_prefix):
            for obj in page.get("Contents", []):
                full_key = obj["Key"]
                if full_key.endswith("/"):
                    continue
                rel_key = full_key[len(s3_prefix) :] if s3_prefix and full_key.startswith(s3_prefix) else full_key
                if not _matches_filters(rel_key, schemas_set, types_set):
                    continue

                def _make_s3_reader(k: str) -> Callable[[], bytes]:
                    def _read() -> bytes:
                        resp = storage.client.get_object(Bucket=storage.config.bucket, Key=k)
                        return resp["Body"].read()

                    return _read

                items.append(RawObjectItem(key=rel_key, reader=_make_s3_reader(full_key)))
    else:
        raw_root = cfg.rawPath
        if not raw_root.exists():
            return []
        for path in sorted(raw_root.rglob("*.json")):
            rel_key = path.relative_to(raw_root).as_posix()
            if not _matches_filters(rel_key, schemas_set, types_set):
                continue

            def _make_file_reader(p: Path) -> Callable[[], bytes]:
                return lambda: p.read_bytes()

            items.append(RawObjectItem(key=rel_key, reader=_make_file_reader(path)))

    items.sort(key=lambda item: item.key)
    return items


def keys_from_schema_metadata(schema_meta: SchemaMetadata, multi_schema: bool = True) -> set[str]:
    """Builds relative RAW keys corresponding to objects present in a SchemaMetadata delta."""
    keys: set[str] = set()
    schema_name = schema_meta.schema_name or ""
    prefix = f"{schema_name}/" if (multi_schema and schema_name) else ""

    for t in schema_meta.tables:
        keys.add(f"{prefix}tables/{t.name}.json")
    for v in schema_meta.views:
        keys.add(f"{prefix}views/{v.name}.json")
    for mv in schema_meta.mviews:
        keys.add(f"{prefix}mviews/{mv.name}.json")
    for co in schema_meta.code_objects:
        folder = co.object_type.lower().replace(" ", "_") + "s"
        keys.add(f"{prefix}{folder}/{co.name}.json")
    for trg in schema_meta.triggers:
        keys.add(f"{prefix}triggers/{trg.name}.json")
    for seq in schema_meta.sequences:
        keys.add(f"{prefix}sequences/{seq.name}.json")
    for idx in schema_meta.indexes:
        keys.add(f"{prefix}indexes/{idx.name}.json")
    for syn in schema_meta.synonyms:
        keys.add(f"{prefix}synonyms/{syn.name}.json")
    return keys


def sync_objects_to_rag(
    cfg: LeaiConfig,
    client: AsyncGatewayClient,
    *,
    storage: Any = None,
    schemas_filter: list[str] | None = None,
    object_types_filter: list[str] | None = None,
    keys_filter: set[str] | None = None,
    workers: int | None = None,
    limit: int = 0,
    delay: float | None = None,
    force: bool = False,
    retry_errors: bool = False,
    dry_run: bool = False,
    on_ready: Callable[[int, int, int], None] | None = None,
    progress_callback: Callable[[int, int, str, str, str | None], None] | None = None,
) -> RagSyncStats:
    """Executes full or incremental extraction and indexing of RAW objects into the gateway RAG archive."""
    manifest_path = cfg.rag.manifest_path
    manifest = RagManifest.load(manifest_path, storage=storage)
    effective_types = object_types_filter if object_types_filter is not None else cfg.rag.object_types
    all_items = collect_raw_objects(
        cfg,
        storage=storage,
        schemas_filter=schemas_filter,
        object_types_filter=effective_types,
    )

    stats = RagSyncStats(cataloged=len(all_items))
    items_to_process: list[RawObjectItem] = []

    for item in all_items:
        if keys_filter is not None and item.key not in keys_filter:
            continue
        if retry_errors:
            related = manifest.find_related_keys(item.key)
            if not any((manifest.get(k) or {}).get("status") == "erro" for k in related):
                continue
        items_to_process.append(item)

    if limit > 0:
        items_to_process = items_to_process[:limit]

    stats.pending = len(items_to_process)
    if on_ready:
        on_ready(stats.cataloged, stats.pending, 0)

    if not items_to_process:
        if not dry_run:
            manifest.save(manifest_path, storage=storage)
        return stats

    annotated_remote: set[tuple[str, str, str]] | None = None
    if storage is not None and getattr(cfg.rag, "include_annotations", True):
        try:
            annotated_remote = storage.list_annotated_objects()
        except Exception:
            annotated_remote = None

    stop_event = threading.Event()
    prev_sigint = None
    prev_sigterm = None
    is_main_thread = threading.current_thread() is threading.main_thread()

    if is_main_thread:

        def _handle_stop(signum, _frame):
            stop_event.set()
            stats.interrupted = True

        prev_sigint = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, _handle_stop)
        if hasattr(signal, "SIGTERM"):
            prev_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGTERM, _handle_stop)

    worker_count = min(3, max(1, workers if workers is not None else cfg.rag.workers))
    delay_s = max(0.0, float(delay if delay is not None else cfg.rag.delay))

    def _process_item(item: RawObjectItem) -> tuple[str, int, int, str | None]:
        if stop_event.is_set():
            return "interrupted", 0, 0, None

        raw_bytes = item.reader()
        docs = build_documents_for_raw_object(
            cfg,
            item,
            raw_bytes,
            storage=storage,
            annotated_remote=annotated_remote,
        )
        if not docs:
            if not dry_run:
                manifest.set_entry(item.key, sha256="", status="ignorado", error="empty or binary")
            return "ignorado", 0, 0, None

        active_doc_keys = {d.doc_key for d in docs}
        if not dry_run:
            for existing_key in manifest.find_related_keys(item.key):
                if existing_key not in active_doc_keys:
                    old_entry = manifest.get(existing_key)
                    old_rid = old_entry.get("request_id") if old_entry else None
                    if old_rid:
                        try:
                            client.rag_delete(str(old_rid))
                        except GatewayAPIError as exc:
                            if exc.status != 404:
                                pass
                    manifest.remove_entry(existing_key)

        item_indexed = 0
        item_skipped = 0
        for doc in docs:
            if stop_event.is_set():
                return "interrupted", item_indexed, item_skipped, None

            prev = manifest.get(doc.doc_key)
            if retry_errors and (not prev or prev.get("status") != "erro"):
                item_skipped += 1
                continue

            text_hash = compute_sha256(doc.text)
            if not force and not retry_errors and prev and prev.get("status") == "indexado" and prev.get("sha256") == text_hash:
                item_skipped += 1
                continue

            if dry_run:
                item_indexed += 1
                continue

            prev_rid = prev.get("request_id") if prev else None
            try:
                c1 = client.extract_bytes(doc.text.encode("utf-8"), doc.filename, mime_type=doc.mime_type)
                if prev_rid:
                    try:
                        client.rag_delete(prev_rid)
                    except GatewayAPIError as exc:
                        if exc.status != 404:
                            raise
                res = client.rag_index(c1)
            except GatewayAPIError as exc:
                manifest.set_entry(
                    doc.doc_key,
                    sha256=text_hash,
                    status="erro",
                    request_id=prev_rid,
                    error=str(exc)[:500],
                )
                if exc.status in (401, 403):
                    stop_event.set()
                    return "fatal", item_indexed, item_skipped, str(exc)
                raise
            except Exception as exc:
                manifest.set_entry(
                    doc.doc_key,
                    sha256=text_hash,
                    status="erro",
                    request_id=prev_rid,
                    error=str(exc)[:500],
                )
                raise

            manifest.set_entry(
                doc.doc_key,
                sha256=text_hash,
                status="indexado",
                request_id=res.get("request_id"),
                trechos=res.get("trechos"),
                alcance=res.get("alcance"),
            )
            item_indexed += 1
            if delay_s > 0:
                time.sleep(delay_s)

        if dry_run and item_indexed > 0:
            return "dry_run", item_indexed, item_skipped, None
        if item_indexed == 0 and item_skipped > 0:
            return "skipped", 0, item_skipped, None
        return "indexado", item_indexed, item_skipped, None

    try:
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = {pool.submit(_process_item, item): item.key for item in items_to_process}
            for idx, future in enumerate(as_completed(futures), start=1):
                item_key = futures[future]
                try:
                    outcome, n_idx, n_skip, detail = future.result()
                    stats.indexed += n_idx if outcome != "dry_run" else 0
                    stats.dry_run += n_idx if outcome == "dry_run" else 0
                    stats.skipped += n_skip
                    if outcome == "ignorado":
                        stats.ignored += 1
                    elif outcome == "fatal":
                        stats.errors += 1
                        stats.fatal_error = detail
                        if detail and len(stats.error_samples) < 10:
                            stats.error_samples.append((item_key, detail))
                        if progress_callback:
                            progress_callback(idx, stats.pending, item_key, "erro", detail)
                        for pending_fut in futures:
                            pending_fut.cancel()
                        break
                    if progress_callback:
                        progress_callback(idx, stats.pending, item_key, outcome, detail)
                except Exception as exc:
                    stats.errors += 1
                    err_str = str(exc)[:500]
                    if len(stats.error_samples) < 10:
                        stats.error_samples.append((item_key, err_str))
                    if progress_callback:
                        progress_callback(idx, stats.pending, item_key, "erro", err_str)

                if not dry_run and idx % 20 == 0:
                    manifest.save(manifest_path, storage=storage)
    finally:
        if not dry_run:
            manifest.save(manifest_path, storage=storage)
        if is_main_thread:
            if prev_sigint is not None:
                signal.signal(signal.SIGINT, prev_sigint)
            if prev_sigterm is not None and hasattr(signal, "SIGTERM"):
                signal.signal(signal.SIGTERM, prev_sigterm)

    return stats
