## [8.1.0] - 2026-11-29
### Added — Agent Foundation
- Seven native on-demand skills installed by the existing isolated agent pack.
- Capability evolution based on supplied meta-skill; project-local development, reuse, validation and explicit activation status.
- Existing autonomy rules and user-only configuration sources remain unchanged.
- Non-destructive skill installation, symlink checks and offline tests.

## [8.0.0] - 2026-11-28
### Added — Autonomie-Schicht & Agenten-Resilienz
- **Autonomie-Profile (`claude_free/agent/autonomy.py`)**: Drei Stufen (`guarded` Standard, `assisted`, `autonomous`) ohne `bypassPermissions`, mit striktem Vorrang restriktiver Projektregeln (`plan`, `dontAsk`, `deny`, `ask`) und `--autonomy-profile`.
- **Fail-Closed PreToolUse-Guard & SessionStart-Recall (`claude_free/agent/hooks.py`)**: Tiefgehende Bash- und Dateipfad-Analyse (blockiert `sudo`, `rm -rf` außerhalb des Projekts, Pipe-to-Shell, Datei-Exfiltration, Force-Push, Secrets, `.git/`- und `.claude/settings*.json`-Schreibzugriffe, Autostart-Dateien) mit Audit-Log-Eintrag; automatischer Session-Start-Recall für aktiven Plan und verifizierte Lektionen.
- **Persistentes Plan-Board (`claude_free/agent/taskboard.py`)**: Projektbezogene Pläne (`s1..sN`) und secret-bereinigte Arbeitsnotizen, die Kontextkompaktierung und Sitzungswechsel überleben (`--plan` + MCP-Tools).
- **Workspace-Intelligenz (`claude_free/agent/workspace.py`)**: Projektkarte (`--project-map`), automatische Check-Erkennung & secret-freie Ausführung (`--checks`), nicht-destruktive Git-Snapshots unter `refs/claude-free/snapshots/*` inkl. Restore-Plan (`--snapshot`).
- **Agent-Pack (`claude_free/agent/pack.py`)**: Spezialisierte Subagenten (`explorer`, `architect`, `reviewer`, `verifier`) und Slash-Commands (`/plan`, `/verify`, `/review`, `/checkpoint`, `/mission`) im isolierten Agentenprofil (`--install-pack`).
- **Autonomer Mission-Runner (`claude_free/agent/mission.py`)**: Zielgerichtete Headless-Missionen (`--mission "Ziel"`) mit Vorab-Snapshot und automatischer Verifikations-/Selbstkorrektur-Schleife (`--max-rounds`, `--verify`, `--dry-run`).
- **Router-Resilienz (`claude_free/core/toolrepair.py`)**: Automatische Schema-Reparatur fehlerhafter `tool_use`-Typen kostenloser Modelle sowie echte Systemprompt-Injektion bei wiederholten identischen Tool-Fehlern (Anti-Loop).
- **MCP-Server V8 (`--agent`)**: 10 neue lokale Agenten-Tools (`cf_plan_*`, `cf_note_add`, `cf_project_map`, `cf_checks_*`, `cf_snapshot_*`; insgesamt 32 Tools mit `--memory --hardware --agent`).

# Changelog

Alle wesentlichen Änderungen an **Claude Free** werden in dieser Datei dokumentiert.

## [7.5.0] — 2026-11-28 (Clean Architecture, Packaging & Audit Release)
### Hinzugefügt
- Standardisiertes PEP-621-Packaging (`pyproject.toml`, `requirements.txt`, `.env.example`, `config.schema.json`, `LICENSE`, `CHANGELOG.md`).
- GitHub-Actions-CI-Pipeline (`.github/workflows/ci.yml`) für Ubuntu und macOS (Python 3.8, 3.10, 3.12).
- Strukturiertes, secret-redaktiertes JSONL-Audit-Logging (`claude_free/core/audit_log.py`, `claude-free --audit-log [N]`) mit `0600`-Rechten, Symlink-Schutz und automatischer Rotation bei 2 MiB.
- Dedizierte Paket- & Audit-Testsuite (`tests/test_audit_and_packaging.py`).

### Geändert
- Flache Modulstruktur sauber in `claude_free/` mit `core/`, `adapters/`, `operators/`, `mcp/` und `cli/` aufgeteilt.
- `claude_free.py` (38,8 KB Monolith) in `cli/launcher.py`, `cli/setup_wizard.py` und `cli/formatters.py` zerlegt.
- `install.py` veröffentlicht nun den gesamten `claude_free/`-Paketbaum atomar und startet via `python3 -m claude_free`.

## [7.4.0] — 2026-11-28
- `--hw-doctor [--json]` mit echtem `mcp_server.py`-Subprozess-Roundtrip, SQLite-FTS5-Prüfung, Linux-Gruppen-Check und `brew`/`apt`-Empfehlungen.
- Automatisches Operator-Playbook (`--append-system-prompt`) im `--hw-operator`-Modus.
- Streng lesende Live-Wrapper für ADB-Paketlisten (`cf_hw_adb_list_packages`) und OBD-II/ELM327 (`cf_hw_obd_query`).
- Ollama-Timeout-Härtung (`API_TIMEOUT_MS=600000`, `CLAUDE_STREAM_IDLE_TIMEOUT_MS=600000`).

## [7.3.0] — 2026-11-28
- Fire TV / Android TV Debloater (`adb_operator.py`) mit geschützter Systempaket-Sperre und 1-Klick-Restore-Skripten.
- Xbox One / Series S Dev-Mode-Check (`--hw-xbox`) und iPhone/iPad-Inspektion (`--hw-ios`).
- OBD-II / ELM327 Read-Only-Decoder (`obd_operator.py`), SSDP/UPnP-LAN-Discovery & Host-Autostart-Audit (`net_security_auditor.py`).
- ES5-kompatibler Legacy-Kiosk-Dashboard-Server (`legacy_kiosk.py`, `--kiosk`).

## [7.2.0] — 2026-11-28
- All-Interface-Hardware-Operator (`hardware_operator.py`): USB-VID/PID-Fingerprinting, Auto-Baud, RFC1918-Netzwerk-Probing, persistente Geräte-Dossiers.
- Zero-Dependency Firmware-Forensik (`firmware_analyzer.py`): Magic-Byte-Signaturen, Entropie-Profil, ELF-Architektur- & Repurpose-Analyse.

## [7.1.0] — 2026-11-28
- SQLite-FTS5-Erfahrungsgedächtnis (`agent_memory.py`), lokaler MCP-stdio-Server (`mcp_server.py`), Fail-Closed Hardware-Bridge (`hardware_bridge.py`) und Provider-Eval (`eval_runner.py`).

## [7.0.0] — 2026-11-28
- OpenAI-kompatibler Adapter (`openai_adapter.py`) für Groq Free Tier und lokales Ollama (Loopback-only).
- Routing-Strategien (`balanced`, `speed`, `quality`, `local-first`, `free-only`), konfigurierbares Kontextfenster, Stale-Read-/Bash-Optimierung und Session-Telemetrie.

## [6.5.0] — Basisversion
- Multi-Provider-Gateway (OpenRouter, Gemini, Grok Opt-in), adaptives 14-Tage-Routing, Read-Deduplizierung, Zweitmeinungen und atomares Quota-Ledger.
