# Home Lab & Home Automation Architecture

> **Status:** Phase 0 (in progress — gateway installed, fleet online)
> **Created:** 2026-02-11
> **Updated:** 2026-02-11
> **Extends:** PROM-20260209-005 (Distributed Infrastructure)
> **Owner:** Josh / Pequeno

This is the canonical reference for the entire home infrastructure: network, compute fleet, home automation, TTRPG station, and how SB ties it all together.

---

## 1. Network Foundation

### Dual-Router Topology

The network uses a dual-router design. The Xfinity gateway remains active (not bridge mode) because the XFi Pod mesh extenders require it. The UniFi Cloud Gateway Ultra (UCG-Ultra) creates a separate internal network behind it.

```
Internet
  │
Xfinity Gateway (<lan-ip-0>/24) ─── WAN + WiFi + XFi Pods
  ├── WiFi clients: phones, tablets, laptops
  ├── Thoth (<lan-ip-23>, WiFi — wired pending ethernet adapter)
  │
  └── [ethernet] ──→ UCG-Ultra WAN (<lan-ip-19>, static reservation)
                         │            DMZ target on Xfinity
                         │
                     UCG-Ultra LAN (<compute-ip-0>/24) ─── Compute VLAN
                         │
                     USW Lite 16 PoE
                         ├── Excalibur (<compute-ip-10>) ── also on WiFi (<lan-ip-210>)
                         ├── Janus (<compute-ip-12>) ────── also on WiFi (<lan-ip-30>)
                         │
                         └── USW Flex Mini (lab)
                              └── Hephaestus (future, <compute-ip-14>)
```

**Key design points:**

- **Xfinity gateway** handles WAN, WiFi, and pod mesh. Stays on <lan-ip-0>/24.
- **UCG-Ultra** is the DMZ host on Xfinity (all unsolicited traffic forwards to it). This makes UCG-Ultra the real firewall for the internal network.
- **Dual-NIC machines** (Excalibur, Janus) have both wired (internal) and WiFi (Xfinity) connections, bridging both networks.
- **Routing:** Internal → Xfinity/Internet works via UCG-Ultra NAT. Xfinity WiFi → Internal works because UCG-Ultra is the DMZ host.

### Switches

| Switch           | Location | Ports | Role                                |
|------------------|----------|-------|-------------------------------------|
| USW Lite 16 PoE  | Main     | 16    | Primary switch, fleet machines, PoE |
| USW Flex Mini    | Lab      | 5     | Lab machines (Hephaestus, future)   |

### Networks

| Network          | Subnet         | Gateway      | Managed by    | Purpose                              |
|------------------|----------------|--------------|---------------|--------------------------------------|
| Xfinity WiFi     | <lan-ip-0>/24    | <lan-ip-1>     | Xfinity       | WiFi clients, WAN, pod mesh          |
| Compute (UniFi)  | <compute-ip-0>/24   | <compute-ip-1>    | UCG-Ultra     | Fleet machines — full inter-node     |
| IoT (future)     | <iot-ip-0>/24   | <iot-ip-1>    | UCG-Ultra     | Smart home devices — isolated        |
| Cameras (future) | <camera-ip-0>/24   | <camera-ip-1>    | UCG-Ultra     | Tapo cameras — isolated, no WAN     |

### Firewall Rules

**UCG-Ultra (internal firewall):**

| From       | To         | Policy                                                    |
|------------|------------|-----------------------------------------------------------|
| Compute    | Compute    | Allow all                                                 |
| Compute    | IoT        | Allow (for HA to manage devices)                          |
| Compute    | Cameras    | Allow (for NVR/recording)                                 |
| IoT        | Compute    | **Deny** (devices cannot reach fleet)                     |
| IoT        | IoT        | Allow (devices may need local discovery)                  |
| IoT        | WAN        | Allow (for cloud-dependent devices — Nest, Govee cloud)   |
| Cameras    | WAN        | **Deny** (footage stays local)                            |
| Cameras    | Compute    | **Deny** (cameras don't initiate; compute pulls via RTSP) |

**Cross-network (Xfinity ↔ Internal):**

| From              | To               | Status                                          |
|-------------------|------------------|-------------------------------------------------|
| Internal → WiFi   | <compute-ip->x → <lan-ip->x | Works (UCG-Ultra NATs outbound)            |
| WiFi → Internal   | <lan-ip->x → <compute-ip->x | Works (Xfinity DMZ → UCG-Ultra)            |
| Dual-NIC machines | Both networks    | Direct access via separate interfaces            |

### DNS / mDNS

- Fleet machines use mDNS on internal network: `excalibur.local`, `janus.local`
- Thoth uses mDNS on Xfinity WiFi: `thoth.local`
- UCG-Ultra DHCP assigns static leases by MAC (see Section 8)
- SSH config on Excalibur maps hostnames to IPs for easy `ssh thoth`, `ssh janus`

### SSH

- Key-based auth between all fleet machines
- Password auth disabled
- `joshua` user on Linux boxes, `admin` user on macOS boxes
- SSH config on Excalibur defines all hosts for easy `ssh thoth`, `ssh janus`, etc.

---

## 2. Compute Fleet

### Excalibur (macOS — Primary Workstation)

| Attribute   | Value                                         |
|-------------|-----------------------------------------------|
| OS          | macOS (darwin)                                |
| Role        | Source of truth, development, governance       |
| User        | `admin`                                       |
| RAM         | 64 GB                                         |
| IP (wired)  | <compute-ip-10> (en8, UniFi internal)              |
| IP (WiFi)   | <lan-ip-210> (en0, Xfinity)                    |
| Status      | **Online** — dual-NIC, both networks          |

Excalibur is Josh's primary machine. The canonical git repo lives here. Claude Code sessions happen here. No long-running daemons in steady state — Excalibur is for interactive work.

**Workloads:**
- Claude Code / SB sessions
- Git canonical (all other machines sync to/from here)
- Development and testing
- Governance authoring

### Thoth (Linux — Compute / Kiln)

| Attribute   | Value                                         |
|-------------|-----------------------------------------------|
| OS          | Linux                                         |
| Role        | Compute, Kiln workloads                       |
| User        | `joshua`                                      |
| IP (WiFi)   | <lan-ip-23> (wlp4s0, Xfinity, static reserved) |
| IP (wired)  | Pending — needs USB ethernet adapter          |
| Git remote  | `joshua@<thoth-ip>:git/AI-Second-Brain.git`   |
| Status      | **Online** — WiFi only                        |

Named for the Egyptian god of knowledge, writing, and measurement. Handles local inference and batch processing.

**Workloads:**
- Ollama inference (embeddings, summarization, pattern detection)
- Manifest regeneration (`sb_manifest_refresh.sh`)
- Batch processing pipelines
- Kiln-tier tasks that don't need GPU

### Janus (Linux — Services / Home Automation)

| Attribute   | Value                                         |
|-------------|-----------------------------------------------|
| OS          | Linux                                         |
| Role        | Services, always-on daemons, Home Assistant   |
| User        | `joshua`                                      |
| IP (wired)  | <compute-ip-12> (enp2s0, UniFi internal)           |
| IP (WiFi)   | <lan-ip-30> (wlp3s0, Xfinity, static reserved) |
| Status      | **Online** — dual-NIC, both networks          |

Named for the Roman god of doorways, transitions, and duality. The always-on services node.

**Workloads:**
- Home Assistant (see Section 3)
- Telegram bot (Pequeno's external interface)
- Orchestrator daemon
- NVR / camera recording
- Cron/scheduled jobs that need 24/7 uptime

### Orpheus (macOS — TTRPG Command Center)

| Attribute   | Value                                         |
|-------------|-----------------------------------------------|
| OS          | macOS                                         |
| Role        | TTRPG station, A/V hub                        |
| User        | TBD                                           |
| IP          | TBD (static on Compute VLAN)                  |
| Status      | **Planned**                                   |

Named for the legendary musician. Dedicated to the tabletop RPG experience — screens, projector, cameras, audio. See Section 4 for full details.

**Workloads:**
- SB TTRPG Companion (character/NPC/session management)
- OBS for camera/projector control
- Audio routing (ambient music, sound effects)
- Display management (player-facing screen, GM screen, projector)

### Hephaestus (Linux — GPU Rendering / Inference)

| Attribute   | Value                                         |
|-------------|-----------------------------------------------|
| OS          | Linux                                         |
| Role        | GPU rendering, inference offload               |
| GPU         | GTX 1070 Ti (8 GB VRAM)                       |
| User        | TBD                                           |
| IP          | TBD (static on Compute VLAN)                  |
| Status      | **Planned**                                   |

Named for the smith god who builds things. The GPU workhorse — limited VRAM but viable for targeted workloads.

**Workloads:**
- Ollama 7B models (inference offload from Thoth)
- Stable Diffusion v1.5 at 512x512 (TTRPG portraits, scene art)
- Whisper batch transcription (session recordings, voice notes)
- Not real-time — batch/queue based

### Fleet Coordination

- **Git as sync mechanism.** JSONL files (ledger, manifests) append cleanly and merge without conflict. Excalibur is canonical; other machines pull/push.
- **Receipt provenance.** Every receipt records `executed_by: "part@host"` so we know which machine performed which action.
- **SSH mesh.** All fleet machines can reach each other via SSH key auth on the Compute VLAN.
- **No single point of failure.** If Excalibur is asleep, Janus keeps services running. If Thoth is busy, Hephaestus can take GPU tasks.

---

## 3. Home Automation (Home Assistant)

### Platform Choice

Home Assistant (HA) on Janus. Rationale:

- Every ecosystem Josh uses has an HA integration
- Local-first: voice control, automations, and camera recording all run locally
- No megacorp cloud dependency for core functions
- UniFi gateway has official HA integration (device tracking, network stats)
- Janus is the always-on services node — perfect host

### Integration Map

| Ecosystem   | Devices                        | HA Integration          | Protocol        | Notes                              |
|-------------|--------------------------------|-------------------------|-----------------|------------------------------------|
| Lutron      | Caseta switches, dimmers       | Official (local)        | Lutron Bridge   | Most reliable; do first            |
| Nest        | Thermostat, Protect (smoke)    | Official (cloud)        | Google API      | Cloud-dependent but stable         |
| Tapo        | Cameras, smart plugs, bulbs    | Community (local)       | RTSP / local API| Cameras via RTSP; plugs via API    |
| Govee       | LED strips, lights             | Community (cloud/BLE)   | Govee API / BLE | Cloud API or BLE via proxy         |
| Meross      | Smart plugs, switches          | Community (local)       | Local API       | Reliable once configured           |
| Switchbot   | Robot vacuum, sensors           | Official (cloud/BLE)    | Switchbot API   | Vacuum + any door/window sensors   |
| HomeKit     | Various (bridge mode)          | Official (local)        | HAP             | HA exposes devices TO HomeKit too  |
| UniFi       | Gateway, APs                   | Official (local)        | UniFi API       | Device presence, network stats     |

### Voice Control (Local-Only)

Wyoming + Whisper + Piper stack — all running on Janus:

- **Wyoming:** HA's voice assistant protocol
- **Whisper:** Speech-to-text (OpenAI Whisper, running locally)
- **Piper:** Text-to-speech (local neural TTS)
- No Alexa, no Google Home, no cloud voice processing
- Wake word detection via openWakeWord (local)
- Satellite devices (ESP32-based or repurposed speakers) in key rooms

### Camera / NVR

- Tapo cameras expose RTSP streams
- HA or Frigate (on Janus) records and manages footage
- Footage stored locally on Janus (expandable storage)
- Camera VLAN has **no WAN access** — footage never leaves the house
- Motion detection triggers HA automations (notifications, lights)

### Climate

- **Nest thermostat** — primary HVAC control via HA
- **Mini-splits** — IR blaster or smart controller via HA (if applicable)
- Temperature/humidity sensors in key rooms feed HA for smarter scheduling
- HA automations: away mode (presence-based), sleep schedule, seasonal presets

### Lighting

- **Lutron Caseta** — wall switches/dimmers (most reliable, do first)
- **Govee** — LED strips and accent lighting
- **Meross** — smart plugs for lamps/non-smart fixtures
- HA scenes: morning, evening, movie, gaming, sleep
- Circadian rhythm automation (color temp shifts throughout day)

### Sensors

- Motion sensors (Switchbot or Zigbee) in hallways, rooms
- Door/window sensors for security awareness
- Water leak sensors near plumbing
- All feed into HA for automation triggers

### Cleaning

- Switchbot robot vacuum
- HA integration for scheduling, room targeting
- "I'm leaving" automation → start vacuum run

### Greenhouse Zone

Automated climate control for the growing space:

- **Temperature sensors** — monitor ambient and soil temp
- **Humidity sensors** — RH monitoring
- **Grow lights** — smart plugs (Meross or Tapo) on timers, HA-controlled photoperiod schedules
- **Exhaust fan** — smart plug, triggered by temp/humidity thresholds
- **Heating pads** — smart plug, triggered by soil/ambient temp lows
- **Humidifier / Dehumidifier** — smart plugs, triggered by RH thresholds
- **HA dashboard** — dedicated greenhouse card showing current conditions vs. targets
- **Alerts** — Telegram notification if conditions drift outside acceptable range

### SB ↔ HA Bridge

- HA exposes a REST API; SB can query state and trigger automations
- Telegram bot (on Janus) can relay commands: `/lights off`, `/climate away`, `/status`
- Automations themselves are governance artifacts — changes go through promotion workflow
- HA state available as SB context (Navigator can factor energy, environment into suggestions)

---

## 4. TTRPG Command Center (Orpheus)

### Hardware Layout

| Component       | Purpose                                       | Notes                         |
|-----------------|-----------------------------------------------|-------------------------------|
| GM screen       | DM notes, SB Companion, initiative tracker    | Primary monitor               |
| Player screen   | Shared maps, handouts, character art           | TV or large monitor           |
| Table projector | Battle maps projected onto table surface       | Top-down projector            |
| Tapo cameras    | Session recording (multiple angles)            | RTSP → Janus NVR             |
| Microphones     | Session audio capture                          | For Whisper transcription     |
| Speakers        | Ambient music, sound effects, voice output     | Connected to audio interface  |

### Software Stack

- **SB TTRPG Companion** — Character repository, NPC workshop, session support, campaign journal (per PROJECT_BRIEF.md)
- **OBS** — Camera switching, projector output, scene management, recording
- **Audio routing** — DAW or Loopback for layering ambient music, sound effects, and voice
- **Image display** — Dedicated app or browser for maps/art on player screen and projector

### Session Workflow

**Pre-Game:**
1. SB Companion: review session prep, NPC notes, encounter plans
2. Load battle maps onto projector/player screen
3. Queue ambient music/playlists
4. Start OBS recording (cameras + screen capture)
5. Start audio recording (for transcription)

**Live Session:**
- GM screen: SB Companion open (initiative, NPC stats, notes)
- Player screen: maps, handouts, character art (switched via OBS scenes)
- Table projector: battle map (grid overlay, fog of war)
- Audio: ambient music plays, sound effects triggered as needed
- Cameras: recording continuously

**Post-Game:**
1. Stop recordings
2. Audio files → Hephaestus for Whisper transcription
3. Transcription → SB for session summary generation
4. AI-generated session illustrations (Stable Diffusion on Hephaestus) from key moments
5. Campaign journal entry created in SB
6. XP/loot updates in character data

### Integration with Hephaestus

- **Image generation:** Stable Diffusion v1.5 on Hephaestus generates NPC portraits, scene illustrations, item art. Queue-based — not real-time during sessions.
- **Transcription:** Whisper on Hephaestus processes session audio into text. Batch job after session ends.
- **Local inference:** 7B models on Hephaestus can generate NPC dialogue, describe scenes, or improvise based on SB context.

### Integration with SB

- Character data stored as structured JSON in SB (per TTRPG Companion project brief)
- NPC personalities and backstories are SB artifacts with provenance
- Session logs become Layer 2 (Total Recall) transcripts
- Campaign decisions tracked as governance artifacts
- Navigator can suggest session prep priorities based on campaign state

---

## 5. SB Integration Layer

### How Pequeno Sees and Controls the Home

SB doesn't replace Home Assistant — it sits above it as an intelligent layer. HA handles device control and automations. SB provides context, intent, and governance.

```
Josh ←→ Telegram ←→ Pequeno (SB) ←→ HA REST API ←→ Devices
                         ↓
                   Governance layer
                   (receipts, policies, approvals)
```

### Telegram as Control Plane

The Telegram bot (already on Janus roadmap) becomes the primary interface for home control:

| Command          | Action                                     |
|------------------|--------------------------------------------|
| `/lights off`    | Turn off all lights (or specified room)     |
| `/lights evening`| Activate evening scene                      |
| `/climate away`  | Set thermostat to away mode                 |
| `/climate home`  | Set thermostat to home mode                 |
| `/status`        | Report home state summary                   |
| `/cameras`       | Snapshot from specified camera              |
| `/greenhouse`    | Current greenhouse conditions vs. targets   |
| `/vacuum start`  | Start vacuum run                            |

These commands go through SB → HA REST API. SB logs every command as a receipt.

### Home State as SB Context

Navigator already factors energy and capacity into suggestions. Home state extends this:

- **Time of day + lighting** → infer whether Josh is winding down or in focus mode
- **Climate state** → comfort awareness
- **Device presence** → home/away detection
- **Greenhouse alerts** → flag if conditions need attention

This is observational — SB reads state, it doesn't act without Josh's command.

### Automation Receipts

When SB triggers an HA action, it logs a receipt:

```json
{
  "id": "REC-20260315-042",
  "type": "home_automation",
  "action": "lights.evening_scene",
  "triggered_by": "josh@telegram",
  "executed_by": "pequeno@janus",
  "timestamp": "2026-03-15T21:30:00Z",
  "status": "completed"
}
```

### Governance: What SB Can Control

| Category          | SB Authority                                     |
|-------------------|--------------------------------------------------|
| Lighting scenes   | Full control via Telegram commands                |
| Climate presets   | Switch between predefined modes only              |
| Vacuum            | Start/stop/schedule                               |
| Cameras           | View snapshots; cannot delete footage             |
| Locks / Security  | **Read-only** — SB can report status, never lock/unlock |
| Greenhouse        | Automated within policy; alerts if out of range   |
| New automations   | Require promotion workflow (PROM-*)               |

**Kill switch:** Josh can disable SB ↔ HA bridge at any time via HA or Telegram `/sb disconnect`.

---

## 6. Security & Governance

### Network Isolation

- IoT devices on VLAN 30 cannot reach Compute VLAN 10
- Cameras on VLAN 40 have no WAN access at all
- Only Janus (HA) bridges Compute ↔ IoT for device management
- Guest Wi-Fi on separate VLAN (not shown) with internet-only access

### No Cloud Dependencies for Critical Functions

- Voice processing: local (Wyoming/Whisper/Piper)
- Camera recording: local (Janus NVR)
- Lighting: Lutron works locally even if internet is down
- Automations: HA runs locally on Janus
- Cloud-dependent devices (Nest, Govee cloud API) degrade gracefully but don't brick the system

### Camera Footage

- All footage stays on Janus local storage
- Camera VLAN blocked from WAN
- Retention policy: TBD (suggest 7-14 days rolling)
- No cloud upload, no third-party NVR services

### IoT Firmware Updates

- Firmware updates allowed on scheduled maintenance windows only
- HA tracks device firmware versions
- Critical security updates applied promptly; feature updates can wait
- Devices that require cloud accounts for updates: accept the tradeoff but minimize exposure

### Local-Only Voice Processing

- No Alexa, Google Home, or Siri integration for voice commands
- Wyoming stack processes speech entirely on Janus
- Wake word models run locally (openWakeWord)
- Voice data never leaves the LAN

### SB Automation Kill Switches

- `/sb disconnect` — disable SB ↔ HA bridge entirely
- Per-category toggles in HA (lighting, climate, vacuum, etc.)
- HA continues to work independently if SB bridge is disabled
- All SB-initiated actions logged in `ledger.jsonl`

---

## 7. Migration Path

Each phase is independently valuable. No phase depends on completing all prior phases (though the order is recommended).

### Phase 0: Network Foundation — **IN PROGRESS**

- ~~Install UniFi gateway~~ **DONE** — UCG-Ultra installed, dual-router topology
- ~~Xfinity DMZ to UCG-Ultra~~ **DONE** — <lan-ip-19> is DMZ host
- ~~Configure Compute VLAN~~ **DONE** — <compute-ip-0>/24 on UCG-Ultra
- ~~Assign static IPs~~ **DONE** — Excalibur, Janus, Thoth all reserved
- ~~SSH config updated~~ **DONE** — `ssh janus` and `ssh thoth` work
- Pending: USB ethernet adapter for Thoth (move to internal wired)
- Pending: Configure IoT and Camera VLANs (when devices are ready)
- Pending: UCG-Ultra local web UI access (currently cloud-only via unifi.ui.com)
- **Value:** Proper network segmentation, stable IPs, foundation for everything else

### Phase 1: Home Assistant + Reliable Integrations

- Install Home Assistant on Janus (HA OS or Docker)
- Integrate Lutron Caseta first (most reliable, local protocol)
- Integrate Nest thermostat
- Basic lighting scenes and climate presets
- **Value:** Unified control of two most-used systems

### Phase 2: Cameras

- Move Tapo cameras to Camera VLAN
- Configure RTSP streams → Janus (Frigate or HA NVR)
- Block camera WAN access at firewall
- Set up motion detection automations
- **Value:** Local-only camera system, no cloud footage

### Phase 3: Remaining Ecosystems

- Tapo smart plugs/bulbs → HA
- Govee lights → HA (cloud API or BLE bridge)
- Meross plugs → HA (local API)
- Switchbot vacuum + sensors → HA
- HomeKit bridge mode (HA exposes devices to HomeKit for phone control)
- **Value:** All smart devices in one dashboard

### Phase 3b: Greenhouse Automation

- Install temperature and humidity sensors in greenhouse
- Smart plugs for grow lights, exhaust fan, heating pads, humidifier
- HA automations for climate control thresholds
- Greenhouse dashboard card in HA
- Telegram alerts for out-of-range conditions
- **Value:** Automated growing environment, less manual monitoring

### Phase 4: Voice Control

- Install Wyoming + Whisper + Piper on Janus
- Configure openWakeWord
- Place satellite devices (ESP32-S3 or repurposed speakers) in key rooms
- Map voice commands to HA scenes and actions
- **Value:** Hands-free local voice control, no cloud assistant

### Phase 5: Hephaestus Online

- Install Linux on GPU PC
- Install Ollama (7B models for Kiln-tier inference)
- Install Stable Diffusion v1.5 (TTRPG art generation)
- Install Whisper (batch transcription)
- Configure SSH key auth, join Compute VLAN
- Add to `hosts.json`
- **Value:** GPU capability for art generation, transcription, local inference

### Phase 6: Orpheus TTRPG Integration

- Set up Orpheus with displays, projector, cameras, audio
- Install and configure OBS
- Set up SB TTRPG Companion
- Configure audio routing (ambient music, effects, recording)
- Test session workflow end-to-end
- **Value:** Fully integrated TTRPG command center

### Phase 7: SB ↔ HA Bridge

- Implement Telegram → HA command routing in SB
- Add home state queries to SB context
- Implement automation receipt logging
- Configure kill switches and governance policies
- Promote automation rules through governance workflow
- **Value:** SB-aware home, intelligent context, unified control plane

---

## 8. IP Assignment Table

### Xfinity Network (<lan-ip-0>/24) — WiFi + WAN

| IP          | Device              | Notes                          | Status   |
|-------------|---------------------|--------------------------------|----------|
| <lan-ip-1>    | Xfinity Gateway     | WAN router, WiFi, DHCP, pods  | Active   |
| <lan-ip-19>   | UCG-Ultra (WAN)     | DMZ host, static reservation   | Active   |
| <lan-ip-23>   | Thoth (WiFi)        | Static reservation             | Active   |
| <lan-ip-30>   | Janus (WiFi)        | Static reservation, backup NIC | Active   |
| <lan-ip-210>  | Excalibur (WiFi)    | Backup NIC                     | Active   |

### Compute VLAN — UniFi Internal (<compute-ip-0>/24)

| IP          | Device              | Notes                          | Status   |
|-------------|---------------------|--------------------------------|----------|
| <compute-ip-1>   | UCG-Ultra (LAN)     | Gateway, DHCP, firewall        | Active   |
| <compute-ip-10>  | Excalibur           | macOS, primary workstation     | Active   |
| <compute-ip-11>  | Thoth               | Linux, compute/Kiln            | Pending  |
| <compute-ip-12>  | Janus               | Linux, services/HA             | Active   |
| <compute-ip-13>  | Orpheus             | macOS, TTRPG station           | Planned  |
| <compute-ip-14>  | Hephaestus          | Linux, GPU rendering           | Planned  |
| <compute-ip-50>+ | Reserved            | Future fleet expansion         |          |

### IoT VLAN (<iot-ip-0>/24) — Future

| IP          | Device              | Notes                          | Status   |
|-------------|---------------------|--------------------------------|----------|
| <iot-ip->x   | DHCP pool           | Smart home devices             | Planned  |
| <iot-ip-10>  | Lutron Bridge       | Static lease                   | Planned  |
| <iot-ip-11>  | Nest Thermostat     | Static lease                   | Planned  |
| <iot-ip-12>  | Switchbot Hub       | Static lease (if used)         | Planned  |

### Camera VLAN (<camera-ip-0>/24) — Future

| IP          | Device              | Notes                          | Status   |
|-------------|---------------------|--------------------------------|----------|
| <camera-ip-10>+ | Tapo cameras        | Static leases, no WAN          | Planned  |

---

## 9. Device Inventory

### Lighting

| Device                | Ecosystem | Count | HA Integration | Status  |
|-----------------------|-----------|-------|----------------|---------|
| Caseta switches       | Lutron    | TBD   | Official       | Pending |
| Caseta dimmers        | Lutron    | TBD   | Official       | Pending |
| LED strips            | Govee     | TBD   | Community      | Pending |
| Smart bulbs           | Tapo      | TBD   | Community      | Pending |
| Smart plugs (lamps)   | Meross    | TBD   | Community      | Pending |

### Climate

| Device                | Ecosystem | Count | HA Integration | Status  |
|-----------------------|-----------|-------|----------------|---------|
| Thermostat            | Nest      | 1     | Official       | Pending |
| Protect (smoke/CO)    | Nest      | TBD   | Official       | Pending |

### Cameras

| Device                | Ecosystem | Count | HA Integration | Status  |
|-----------------------|-----------|-------|----------------|---------|
| Indoor cameras        | Tapo      | TBD   | RTSP           | Pending |
| Outdoor cameras       | Tapo      | TBD   | RTSP           | Pending |

### Sensors & Cleaning

| Device                | Ecosystem | Count | HA Integration | Status  |
|-----------------------|-----------|-------|----------------|---------|
| Robot vacuum          | Switchbot | 1     | Official       | Pending |
| Motion sensors        | TBD       | TBD   | TBD            | Planned |
| Door/window sensors   | TBD       | TBD   | TBD            | Planned |

### Greenhouse

| Device                | Ecosystem | Count | HA Integration | Status  |
|-----------------------|-----------|-------|----------------|---------|
| Temp/humidity sensors | TBD       | TBD   | TBD            | Planned |
| Grow light plugs      | Meross/Tapo| TBD  | Community      | Planned |
| Exhaust fan plug      | Meross/Tapo| 1    | Community      | Planned |
| Heating pad plugs     | Meross/Tapo| TBD  | Community      | Planned |
| Humidifier plug       | Meross/Tapo| 1    | Community      | Planned |

### Network

| Device                | Ecosystem | Count | HA Integration | Status   |
|-----------------------|-----------|-------|----------------|----------|
| UCG-Ultra             | UniFi     | 1     | Official       | Active   |
| USW Lite 16 PoE       | UniFi     | 1     | Official       | Active   |
| USW Flex Mini          | UniFi     | 1     | Official       | Active   |
| Xfinity Gateway        | Xfinity   | 1     | —              | Active   |
| XFi Pod (extender)     | Xfinity   | 2     | —              | Active   |

---

## Appendix: Naming Convention

All fleet machines are named from mythology, matching their roles:

| Name         | Origin                                      | Role Alignment                        |
|--------------|---------------------------------------------|---------------------------------------|
| Excalibur    | Arthurian legend — the sovereign blade       | Primary machine, source of truth      |
| Thoth        | Egyptian god of knowledge and writing         | Compute, knowledge processing         |
| Janus        | Roman god of doorways and transitions         | Services gateway, always-on bridge    |
| Orpheus      | Greek musician who charmed all with his art   | TTRPG — storytelling, music, art      |
| Hephaestus   | Greek smith god, divine craftsman             | GPU forge — builds images, processes  |
