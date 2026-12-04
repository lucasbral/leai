# Provedores de LLM Suportados

O LEAI possui um cliente HTTP REST nativo e ultraleve, dispensando SDKs externos pesados para se comunicar com as principais APIs de Inteligência Artificial do mercado.

---

## 🌐 Provedores Suportados e Variáveis de Ambiente

| Provedor | Parâmetro em `leai.yml` | Variável de Ambiente | Modelos Recomendados |
| :--- | :--- | :--- | :--- |
| **Ollama (Local / Grátis)** | `ollama` | Nenhuma (requer Ollama local) | `qwen2.5-coder:latest`, `llama3.1`, `mistral` |
| **Local (LM Studio / vLLM)** | `local` ou `custom` | Nenhuma (requer servidor local ativo) | `qwen2.5`, `meta-llama-3.1-8b-instruct` |
| **Google Gemini** | `gemini` | `GEMINI_API_KEY` | `gemini-2.5-flash`, `gemini-1.5-pro` |
| **OpenAI** | `openai` | `OPENAI_API_KEY` | `gpt-4o`, `gpt-4o-mini`, `o3-mini` |
| **Anthropic Claude** | `claude` / `anthropic` | `ANTHROPIC_API_KEY` | `claude-3-5-sonnet-20241022`, `claude-3-5-haiku-20241022` |
| **DeepSeek** | `deepseek` | `DEEPSEEK_API_KEY` | `deepseek-chat`, `deepseek-reasoner` |
| **Qwen (Alibaba)** | `qwen` | `DASHSCOPE_API_KEY` | `qwen-plus`, `qwen-max`, `qwen-turbo` |
| **Moonshot Kimi** | `kimi` | `MOONSHOT_API_KEY` | `moonshot-v1-8k`, `moonshot-v1-32k` |
| **Grok / xAI** | `grok` ou `xai` | `GROK_API_KEY` / `XAI_API_KEY` | `grok-2-latest` |
| **Async AI Gateway** | `gateway` (ou qualquer nome com `protocol: "async_gateway"`) | `AI_GATEWAY_TOKEN` | Configurável (ex: `gemma-4-e4b-it`, `default`) |

---

## ⚙️ Exemplos de Configuração no `leai.yml`

O LEAI suporta configurações globais e sobrescritas granulares por provedor:

```yaml
ai:
  default_provider: "ollama"      # Provedor ativo padrão
  temperature: 0.2                # Temperatura global (0.0 a 1.0)
  timeout: 300.0                  # Timeout global em segundos
  max_history_turns: 15           # Janela de memória do chat (turnos)
  max_agent_iterations: 10        # Limite máximo de chamadas de tools do agente
  max_subagent_iterations: 5      # Limite de iterações de subagentes especialistas

  providers:
    # 1. Ollama local
    ollama:
      base_url: "http://localhost:11434/v1"
      model: "qwen2.5-coder:latest"
      temperature: 0.1
      timeout: 300.0

    # 2. Servidor local OpenAI-compatível (LM Studio, vLLM, LocalAI)
    local:
      base_url: "http://localhost:1234/v1"
      model: "qwen2.5"
      temperature: 0.1

    # 3. Google Gemini
    gemini:
      api_key: "${GEMINI_API_KEY}"
      model: "gemini-2.5-flash"

    # 4. OpenAI
    openai:
      api_key: "${OPENAI_API_KEY}"
      model: "gpt-4o-mini"
      temperature: 0.2
      timeout: 120.0

    # 5. Gateway Corporativo Assíncrono (qualquer nome de provedor pode usar protocol: "async_gateway")
    gateway:
      protocol: "async_gateway"
      base_url: "${AI_GATEWAY_URL}"
      api_key: "${AI_GATEWAY_TOKEN}"
      model: "${AI_GATEWAY_MODEL}"
      temperature: 0.05
      max_tokens: 3072
      execution_mode: "auto"           # "auto" (sync <= sync_char_limit, senão async), "sync" ou "async"
      sync_char_limit: 8000
      sync_timeout: 45.0
      poll_interval: 2.5
      max_poll_time: 900.0
      max_retries: 5
      tool_calling: "json_schema"      # "json_schema", "prompt" ou "disabled"
      ssl_verify: true
      ca_bundle: "${AI_GATEWAY_CA_BUNDLE:-}"
      traceparent: true
      endpoints:
        sync_path: "/infer/completions"
        async_submit_path: "/infer/async/generate"
        async_progress_path: "/infer/progress/{request_id}"
        async_results_path: "/infer/results/{request_id}"
        async_cancel_path: "/infer/cancel/{request_id}"
```

### Recursos do Protocolo `async_gateway`
* **Roteamento Sync/Async Transparente:** Chamadas curtas usam `sync_path`; requisições acima de `sync_char_limit` (ou que excedam o limite síncrono) são roteadas automaticamente para a fila assíncrona com polling e cancelamento em timeout.
* **Tool Calling Estruturado (`json_schema`):** Compatível com todo o loop agêntico (`leai chat`, `leai ask`, `leai agent`, `leai workflow`), traduzindo histórico de ferramentas e forçando saída JSON estrita.
* **Resiliência Corporativa:** Respeita `Retry-After` em HTTP `429`/`503`, trata respostas não-JSON de proxies de borda, suporta `ca_bundle` TLS customizado e envia cabeçalho W3C `traceparent`.
* **Carga e Busca no Acervo RAG (`leai rag` e `leai update --rag`):** Suporta os escopos `extract` e `rag` para carga full/incremental de objetos `RAW` (local ou SeaweedFS S3) com checkpoint SHA-256 em manifesto JSON (`.leai/rag_manifest.json`).

---

## 🧪 Validando Modelos com `leai models`

Execute o comando a seguir para listar os modelos disponíveis:

```bash
# Listar modelos do provedor configurado como padrão
leai models

# Listar modelos de um provedor específico
leai models -p gemini
leai models -p ollama
