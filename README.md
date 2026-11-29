# Claude Free V8.1 — Multi-Provider Gateway, Self-Improving Memory & Legacy Hardware Operator

Ein einziger Startbefehl (`claude-free`) für das unveränderte originale **Claude Code** — mit lokalem Multi-Provider-Gateway (OpenRouter, Gemini, Groq, lokales Ollama, optional Grok), lokalem SQLite-FTS5-Erfahrungsgedächtnis, strukturiertem Audit-Logging und einer **fail-closed Hardware-Operator-Suite** mit **22 lokalen MCP-Tools** für ältere Alltags-, Netzwerk-, Konsolen-, Mobil- und Fahrzeug-Hardware.

**Zero external Python dependencies:** Das gesamte Projekt läuft ausschließlich auf der **Python 3.8+ Standardbibliothek** (`dependencies = []` in `pyproject.toml`).

## Architektur & Paketstruktur

```text
claude-free (CLI / Wrapper)
  ├── claude_free/
  │   ├── cli/         launcher.py · setup_wizard.py · formatters.py
  │   ├── core/        router.py · context_optimizer.py · review.py
  │   │                eval_runner.py · agent_memory.py · audit_log.py
  │   ├── adapters/    openai_adapter.py (Groq + lokales Loopback-Ollama)
  │   ├── mcp/         mcp_server.py (JSON-RPC 2.0 stdio, 22 Tools + Audit-Log)
  │   └── operators/   hardware_bridge.py · hardware_operator.py · firmware_analyzer.py
  │                    adb_operator.py · obd_operator.py · net_security_auditor.py
  │                    legacy_kiosk.py · hw_doctor.py
  ├── pyproject.toml · requirements.txt · config.schema.json · .env.example
  ├── install.sh · install.py · uninstall.sh · LICENSE · CHANGELOG.md
  └── .github/workflows/ci.yml
```

### Datenfluss & Isolation

```text
Original Claude Code (isoliertes Profil unter ~/.local/share/claude-free/agent/)
   ├── HTTP Loopback + Zufallstoken ──► Core Router ──► OpenRouter / Gemini / Groq / Ollama / Grok
   └── MCP over stdio (--mcp-config) ──► mcp_server.py ──► SQLite FTS5 Memory & Hardware Operators
                                                              └──► audit.jsonl (0600, secret-redacted)
```

* API-Schlüssel verlassen niemals den Launcher-Prozess; Claude Code erhält ausschließlich ein kurzlebiges Loopback-Sitzungstoken.
* Alle Provider-Antworten und Tool-Calls werden vor der SSE-Ausgabe vollständig gepuffert und validiert (kein halb emittierter Tool-Call bei Failover).

## Installation (macOS / Linux)

Voraussetzung: **Python 3.8+** und ein installiertes originales `claude`-CLI.

### Option A — Atomarer Release-Installer (empfohlen, ohne `pip`)

```bash
cd ~/Downloads/claude-free-v8.1
bash install.sh
export PATH="$HOME/.local/bin:$PATH"
claude-free --setup
claude-free --hw-doctor
claude-free --doctor
```

### Option B — Standard-Python-Packaging (`pyproject.toml`)

```bash
pip install .
# oder editierbar für Entwicklung:
pip install -e .
```

## Konfigurationsreferenz (`config.schema.json`)

Die Konfiguration liegt atomar mit Dateirechten `0600` unter `~/.local/share/claude-free/config.json` (Vorlage für optionale Umgebungsvariablen: `.env.example`, vollständiges Schema: `config.schema.json`).

| Schlüssel | Typ / Werte | Standard | Zweck |
|---|---|---|---|
| `OPENROUTER_API_KEY` | `sk-or-...` | — | OpenRouter Gratis-Router (`openrouter/free`) |
| `GEMINI_API_KEY` + `gemini_free_project_confirmed` | String + `true` | `false` | Gemini Developer API (nur kostenloses Projekt) |
| `GROQ_API_KEY` + `groq_free_tier_confirmed` | `gsk_...` + `true` | `false` | Groq Free Tier (ultraschnelle Tool-Loops) |
| `ollama_enabled` + `routing.ollama.base_url` | `bool` + Loopback-URL | `false` | Lokales Ollama/OpenAI (nur `127.0.0.1`/`localhost`/`::1`) |
| `XAI_API_KEY` + `grok_credit_opt_in` | String + `true` | `false` | Optionales Grok (explizite Credit-Freigabe) |
| `routing_strategy` | `balanced`, `speed`, `quality`, `local-first`, `free-only` | `balanced` | Standard-Routing-Strategie |
| `context_window` | `16384`–`262144` | `32768` | Kontextfenster für Claude Code |
| `compact_historical_reads` / `compact_stale_reads` / `compact_tool_duplicates` / `trim_old_bash` | `bool` | `false` | Opt-in Wire-Kontextverdichtung |
| `agent_memory_mcp` | `bool` | `false` | SQLite-FTS5-Erfahrungsgedächtnis standardmäßig anbinden |
| `second_opinion` / `review_allow_grok` | `bool` | `false` | Gezielte Zweitmeinungen bei Review-Aufträgen |

## Alle 22 lokalen MCP-Tools (`--hw-operator`)

Im Modus `claude-free --hw-operator` werden automatisch das Operator-Playbook (`--append-system-prompt`), das lokale Erfahrungsgedächtnis und alle Hardware-Operator-Tools per `--mcp-config` eingebunden:

| Kategorie | MCP-Tools | Sicherheitsgrenze |
|---|---|---|
| **Selbstverbesserung (Memory)** | `cf_memory_search`, `cf_memory_record`, `cf_memory_feedback` | Automatische Secret-Redaktion, SQLite `0600` |
| **Multi-Interface-Discovery** | `cf_hw_list_devices`, `cf_hw_serial_read`, `cf_hw_serial_autobaud`, `cf_hw_discover_lan`, `cf_hw_probe_local_net` | Strikter Read-Only-Standard, nur RFC1918-IPs, Whitelist für Ports |
| **Firmware & Dossiers** | `cf_hw_analyze_firmware`, `cf_hw_dossier_save`, `cf_hw_dossier_list` | Rein lesende Forensik (64 MiB Limit), lokale `0600`-Dossiers |
| **Fire TV / Android TV / Xbox / iOS** | `cf_hw_adb_list_packages`, `cf_hw_adb_classify_packages`, `cf_hw_adb_debloat_plan`, `cf_hw_probe_xbox`, `cf_hw_inspect_ios` | Kritische Systempakete gesperrt, 1-Klick-Restore-Skript, kein autonomes Ausführen |
| **OBD-II & Host-Security** | `cf_hw_obd_query`, `cf_hw_obd_decode`, `cf_hw_audit_host` | Streng Read-Only (niemals Mode 04 Clear-DTC), keine Prozess-Kills |
| **Backup-Gate & Flash-Pläne** | `cf_hw_register_backup`, `cf_hw_plan_modification`, `cf_hw_legacy_ssh_plan` | Double-Read-SHA-256-Pflichtbackup, `--hw-mode write` + `--hw-allow`, Dry-Run-Vorschau |

Jeder MCP-Tool-Aufruf wird secret-redaktiert in `~/.local/share/claude-free/audit.jsonl` protokolliert (`claude-free --audit-log 25`).

## CLI-Referenz

| Befehl | Beschreibung |
|---|---|
| `claude-free` | Startet Claude Code mit automatischem Multi-Provider-Routing |
| `claude-free --setup` | Interaktiver Setup-Assistent für Keys, Ollama, Strategien & Limits |
| `claude-free --doctor` | Live-API-Tool-Test pro Provider + End-to-End-Read-Test mit `claude` |
| `claude-free --hw-doctor [--json]` | Prüft MCP-Server über `stdio`, SQLite-FTS5, Gruppenrechte & Hardware-Tools |
| `claude-free --eval [--json]` | Reproduzierbare Provider-Benchmark-Suite (Tool-Präzision & Diagnose) |
| `claude-free --status [--pretty]` | Lokale Quotas, Cooldowns, Tokenstatistik & 14-Tage-Performance |
| `claude-free --models` | Übersicht aller aktiven/inaktiven Provider, Modelle & Strategien |
| `claude-free --lessons [Suche]` | Durchsucht gespeicherte Erfahrungslektionen im Terminal |
| `claude-free --audit-log [N]` | Zeigt die letzten N Einträge aus dem Hardware-/MCP-Audit-Log |
| `claude-free --hw-discover` | SSDP/UPnP-LAN-Discovery + iOS + lokale Schnittstellen |
| `claude-free --hw-scan` | Multi-Bus-Scan (Serial, USB-VID/PID, I2C, SPI, GPIO, Bluetooth) |
| `claude-free --hw-probe <IP>` / `--hw-audit-ip <IP>` | Non-destruktive LAN-Banner- & Security-Prüfung (nur RFC1918) |
| `claude-free --hw-analyze <dump.bin>` | Firmware-/Flash-Dump-Forensik inkl. Entropie & Repurpose-Ideen |
| `claude-free --hw-adb-plan <dev> <pkgs>` | Reversibler Fire-TV-/Android-TV-Debloat-Plan inkl. 1-Klick-Restore |
| `claude-free --hw-xbox <IP>` / `--hw-ios` | Xbox-Dev-Mode-Portal-Check / iPhone- & iPad-Inspektion |
| `claude-free --hw-obd-decode <hex>` | Offline-Decoder für OBD-II Mode-03-Fehlercodes |
| `claude-free --hw-audit-local` | Read-Only-Prüfung von Autostart-Einträgen & verdächtigen Prozessen |
| `claude-free --kiosk [--kiosk-port 8765] [--kiosk-bind 127.0.0.1\|0.0.0.0]` | ES5-Legacy-Dashboard-Server für alte iPads, Kindles, Fire TV & Xbox |
| `claude-free --hw-operator [--hw-allow DEV] [--hw-mode read-only\|write]` | Startet Claude Code im vollständigen Hardware-Operator-Modus |

## Voraussetzungen & Troubleshooting

* **Fehlende System-Tools (`adb`, `flashrom`, `ideviceinfo`, `esptool`, `openocd`):** `claude-free --hw-doctor` zeigt dir direkt den passenden `brew install`- (macOS) oder `sudo apt install`-Befehl an.
* **Linux-Berechtigungen für `/dev/ttyUSB*`:** Falls serielle Ports `Permission denied` melden: `sudo usermod -aG dialout,plugdev "$USER"` ausführen und neu anmelden.
* **macOS-Keychain-Konflikt bei Claude Code:** Falls ein bestehender Claude-Login im Keychain stört, `/logout` ausführen und `claude-free` neu starten.
* **Langsame lokale Ollama-Modelle:** `API_TIMEOUT_MS` und `CLAUDE_STREAM_IDLE_TIMEOUT_MS` werden automatisch auf 600 s gesetzt; stelle in Ollama `OLLAMA_CONTEXT_LENGTH` mindestens auf `32768`.
* **Blockierte Cooldowns nach Netzwechsel:** `claude-free --reset-cooldowns` setzt nur lokale Backoff-Cooldowns zurück, ohne bestehende Quota-Zähler zu verändern.

## Tests & CI

```bash
python3 -m unittest discover -s tests -v
```

Die CI-Pipeline unter `.github/workflows/ci.yml` führt `compileall`, die komplette Offline-Testsuite und die Schema-Prüfung auf Ubuntu und macOS über Python 3.8, 3.10 und 3.12 aus.


## Autonomie & Agenten-Fähigkeiten (V8.0)

- **Autonomie-Profile**: `claude-free --assisted` (Lesen + Projekt-Checks ohne Rückfrage) oder `claude-free --autonomous` (`acceptEdits` + lokale Commits + Guard-Hook + Recall-Hook). Standard bleibt `guarded`. Profil prüfen: `claude-free --autonomy-profile autonomous`.
- **Autonome Missionen mit Prüfschleife**: `claude-free --mission "Tests für Modul X ergänzen und grün machen" --max-rounds 3` (vorab mit `--dry-run` prüfbar). Erstellt vorab einen Git-Snapshot, führt Projekt-Checks aus und korrigiert Fehlschläge gezielt in der nächsten Runde.
- **Persistentes Plan-Board & Workspace-Tools**: `claude-free --plan`, `claude-free --project-map`, `claude-free --checks`, `claude-free --snapshot create vor-umbau`, `claude-free --install-pack`.
- **Agent-Pack**: Installiert 4 spezialisierte Subagenten (`explorer`, `architect`, `reviewer`, `verifier`) und 5 Slash-Commands (`/plan`, `/verify`, `/review`, `/checkpoint`, `/mission`) in das isolierte Profil.
- **Router-Resilienz**: Repariert fehlerhafte Tool-Argument-Typen freier Modelle anhand von `input_schema` und injiziert Anti-Loop-Hinweise direkt in den Modellkontext.

<!-- coderabbit-ai-generated:v1 -->

<!-- coderabbit-ai-generated-section:v1:7ead259be777dd2f67dc419020f2c392ac3e73235ea24ce5ec2d0fce06760e0c -->

## V8.1 – Agent Foundation

`claude-free --install-pack` installiert zwölf native Skills als `skills/<name>/SKILL.md` im isolierten Profil `~/.local/share/claude-free/agent/`. Der Agent-Pack installiert sie auch beim Start mit Agent-MCP, `--autonomous` oder einer Mission. Bestehende Skills bleiben standardmäßig erhalten: Bei einem Upgrade werden neue Skills hinzugefügt, vorhandene Versionen aber nicht aktualisiert. `claude-free --install-pack --force` überschreibt sämtliche mitgelieferten Skill-, Agenten- und Command-Namen; eigene Anpassungen vorher sichern. Keine zusätzlichen Python-Abhängigkeiten.

- `autonomous-skill-evolution`: entwickelt bei belegtem Bedarf projektlokale Fähigkeiten.
- `autonomous-project-intelligence`: versteht das Projekt und führt die gemeinsame Entwicklungsstrategie und den Plan.
- `persistent-project-knowledge`: sichert Fortschritt, Entscheidungen und überprüfte Erkenntnisse.
- `adaptive-agent-orchestration`: koordiniert verfügbare und autorisierte Agenten mit klarer Zuständigkeit.
- `autonomous-decision-engine`: vergleicht Ansätze und entscheidet anhand der verfügbaren Befunde.
- `independent-quality-assurance`: prüft Ergebnisse und tatsächliche Tests.
- `architecture-governance`: prüft Architekturgrenzen und bestehende Verträge.
- `resource-context-intelligence`: begrenzt Kontextverbrauch und wiederholte Arbeit.
- `autonomous-research-engine`: recherchiert gezielt und dokumentiert Quellen und Unsicherheit.
- `autonomous-experimentation`: prüft Hypothesen in begrenzten, isolierten Experimenten.
- `adversarial-self-review`: sucht gezielt Gegenbeispiele und Schwachstellen.
- `predictive-impact-analysis`: verfolgt Auswirkungen auf Aufrufer, Daten und Schnittstellen.

### Zusammenspiel und Speicher

Die Projektintelligenz hält einen Plan für das Nutzerziel; Orchestrierung koordiniert dessen Ausführung. Impact-Analyse und Architekturprüfung liefern Randbedingungen, Recherche und Experimente liefern Evidenz. Die Entscheidungsinstanz wählt einen Ansatz; Review und Qualitätssicherung prüfen ihn. Übergaben enthalten relevante Pfade, Befunde, Quellen oder Prüfergebnisse sowie offene Unsicherheit. Neue Erkenntnisse fließen in denselben Plan und, falls dauerhaft nützlich, in bestehende Projektdokumentation oder den vorhandenen Speicher zurück. Die Skills schaffen weder Berechtigungen noch neue Werkzeuge.

Das Plan-Board liegt unter `~/.local/share/claude-free/tasks/` und ist über den aufgelösten Projektpfad zugeordnet; es liegt nicht im Projektverzeichnis. Seine Notizen sind begrenzt und ältere können entfallen. Die optionale Memory-Datenbank `~/.local/share/claude-free/lessons.db` ist profilweit geteilt; Projektfilter sind optional und keine Isolationsgrenze. Projektübergreifende Erkenntnisse müssen vor Übernahme im aktuellen Kontext geprüft werden. Für dauerhafte Architekturentscheidungen vorhandene Projektdokumentation nutzen. Fehlen MCP, persistenter Speicher, Schreibrechte, Recherchezugang oder Subagenten, sind die jeweiligen Fähigkeiten entsprechend eingeschränkt.

Start: `claude-free --autonomous`, dann `/skills` bzw. `/autonomous-skill-evolution`. Der Wrapper behält `--setting-sources user` bei; neue Projekt-Skills werden daher nicht als automatisch nativ geladen vorausgesetzt. Ein vom Agenten erstellter oder vom Nutzer autorisierter und geprüfter Skill kann im Projekt explizit gelesen und angewendet werden. Die Installation in das globale isolierte Profil und die Aktivierung ausführbarer Plugins sind keine selbst vergebenen Agentenrechte. Plugin-Quellen dürfen im autorisierten Projekt entwickelt und getestet werden; tatsächliche Installation/Aktivierung erfolgt über unterstützte Mechanismen und erforderliche Freigaben. Die Schutzmechanismen bleiben unverändert.

Dokumentation: https://code.claude.com/docs/en/skills und https://code.claude.com/docs/en/plugins. Native Discovery und tatsächliches Modellverhalten müssen im installierten Claude Code live geprüft werden; Offline-Tests allein belegen das nicht.


<!-- /coderabbit-ai-generated:v1 -->
# fucking-agents-claude-code-mod
