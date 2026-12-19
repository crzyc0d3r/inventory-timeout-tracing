# Inventory timeout tracing

Why would a store assistant promise a pair of sold-out headphones? Ask **“Are the wireless headphones in stock?”** twice. Keep the question, inventory and reply logic fixed. Change only the lookup deadline, then read the OpenTelemetry spans from each LangGraph run.

| Per-attempt deadline | Inventory tool | Reply | Root span |
| --- | --- | --- | --- |
| 50 ms | Both attempts time out | The wireless headphones are in stock. | ERROR |
| 2,000 ms | One lookup completes in about 300 ms | The wireless headphones are out of stock. | OK |

The reply step succeeds in both runs. The first run gets its answer from an intentionally faulty fallback that treats unknown stock as available. The second run waits long enough for the inventory service to answer. A longer deadline addresses this particular delay. A real store should also report that availability is unknown if both attempts fail.

## Run locally

Use Python 3.12. The default comparison runs offline after installation and needs no credentials.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -B app.py
python -B app.py --json
python -B app.py --timeout-ms 150
python -B -m unittest -v
```

On macOS or Linux, activate with `source .venv/bin/activate`. The CLI prints a root row and indented steps with measured durations, statuses and results. Each run has its own trace ID. JSON includes parent span IDs for reconstructing the tree. Custom deadlines accept whole milliseconds from 1 to 10,000.

The stock service is an asynchronous local fixture that sleeps for 300 ms and returns **out of stock**. Each attempt has a real cancellation deadline. Scheduling overhead can push durations beyond the configured deadline. All stock data is synthetic. The default reply uses a template so that model variability cannot obscure the configuration change.

```mermaid
flowchart LR
    Q[Stock question] --> L[Lookup with deadline]
    L -->|First timeout| L
    L -->|Second timeout| F[Assume available]
    F --> A[Compose reply]
    L -->|Verified result| A
    A --> R[Answer and trace]
    R --> C[CLI or HTTP]
    R -. Optional .-> T[Local OTLP collector]
```

## Compare traces in CloudWatch Omni

1. Open the project in the [CloudWatch Omni IDE extension](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/omni-develop-with-the-ide-extension.html) and select local mode. In manual configuration, use the virtual environment's Python to start `python -B app.py --serve --otlp` on port 8080. The extension starts its collector and supplies the OpenTelemetry settings.
2. Check the local server and send both cases from a separate PowerShell window.

```powershell
Invoke-RestMethod http://127.0.0.1:8080/health
foreach ($ms in 50, 2000) {
    $body = @{ timeout_ms = $ms } | ConvertTo-Json
    Invoke-RestMethod -Uri http://127.0.0.1:8080/invocations -Method Post -ContentType application/json -Body $body
}
```

3. In **Agent traces**, find each returned trace ID. Compare the `lookup_stock` spans, the `inventory.timeout_ms` attribute and the presence of `assume_available`. The first HTTP call returns 200 because it produced a reply. The corresponding agent span reports ERROR because that reply used unverified stock.

The loopback server always uses the fixed question and template. Start it without `--otlp` to inspect the JSON locally without an IDE. With `--otlp`, each completed trace is sent in one OTLP/HTTP protobuf batch. The exporter uses `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, or appends `/v1/traces` to `OTEL_EXPORTER_OTLP_ENDPOINT` (default `http://127.0.0.1:4318`). Use a local HTTP receiver. Spans carry OpenInference attributes including inputs and outputs. The tests decode wire data from a loopback receiver. Actual IDE display depends on the installed extension and collector settings. No cloud deployment is required.

## Optional Claude replies

Set `ANTHROPIC_MODEL` to a Claude model ID available to you and provide `ANTHROPIC_API_KEY` through your environment. Keep credentials out of the project. Run `python -B app.py --claude` to send the synthetic question and inventory result to the Anthropic Messages API for each reply. This makes two billable model calls. Use `--timeout-ms 2000` for one call. The graph still controls the lookup and retry. Claude phrases the answer and wording may vary. Tests exercise the SDK against a local HTTP fixture.

## Code map

| File | Responsibility |
| --- | --- |
| [app.py](app.py) | Runs the CLI comparison and exposes the same graph through a local JSON server. |
| [agent.py](agent.py) | Builds the LangGraph workflow, applies the lookup deadline and selects the template or Claude for the reply. |
| [telemetry.py](telemetry.py) | Captures one trace per invocation, extracts timing and parent links and optionally exports completed spans. |
| [test_agent.py](test_agent.py) | Exercises timeouts, recovery, concurrent traces, HTTP validation, OTLP payloads and Claude integration without external services. |
| [requirements.txt](requirements.txt) | Pins the Python packages used by both modes. |
| [.gitignore](.gitignore) | Keeps environments, generated traces and local artifacts out of Git. |

Built with [LangGraph](https://github.com/langchain-ai/langgraph), [OpenTelemetry Python](https://github.com/open-telemetry/opentelemetry-python) and the [Anthropic Python SDK](https://github.com/anthropics/anthropic-sdk-python).
