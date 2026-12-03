# lab-tensorboard

External [Labrys](../../README.md) subcommand for incrementally syncing remote TensorBoard event logs (`*tfevents*`) from Kubernetes cluster shared storage and serving TensorBoard locally on `127.0.0.1`.

## Design

- **Process isolation**: Invokes the official `lab` CLI over subprocesses only. Never imports Labrys internals or reads 1Password tokens or Kubernetes credentials.
- **Read-only remote sync**: Lists `*tfevents*` files with bounded NDJSON pagination, applies CRC32-verified append-only byte tails for growing files in a single `exec` batch, and falls back to `kubectl cp --retries=-1` via an isolated staging directory for cold or rewritten files.
- **Encrypted local state**: Stores cluster configuration and per-field input history in `~/.config/lab-tensorboard/state.enc` (`0600`, Fernet-encrypted with a key held in macOS Keychain).
- **Labrys-native terminal UX**: Shares Labrys's Rich visual theme, exit codes (`0 / 2 / 3 / 4 / 8 / 130`), `--json` schema (`schema_version: 1`), and inline `Tab`-completing forms.

## Installation

Install alongside `lab` in its own isolated `uv` tool environment. From the repository root:

```sh
uv tool install ./extensions/lab-tensorboard
```

For local development (editable install):

```sh
uv tool install --editable ./extensions/lab-tensorboard
```

## Usage

### Configure a cluster source

Run the interactive form (supports ghost suggestions, `Tab` completion, and `↑`/`↓` history):

```bash
lab-tensorboard config set
```

Or pass flags directly:

```bash
lab-tensorboard config set <cluster-id> \
  --namespace <namespace> \
  --pod <running-pod> \
  --remote-dir /path/to/tensorboard/root
```

Inspect or edit configuration anytime:

```bash
lab-tensorboard config show
lab-tensorboard config logdir ~/.cache/lab-tensorboard/runs
lab-tensorboard config remove <cluster-id>
```

### Launch TensorBoard with live sync

```bash
lab-tensorboard
```

- Prompts for session duration with `Tab`-completing history (or pass `-d 24h` to skip the prompt).
- Authorizes through Labrys natively, syncs all configured clusters concurrently, and opens `http://127.0.0.1:6006`.
- Polls every 30 seconds (`--interval`) and stops TensorBoard immediately with a macOS notification if the Labrys session ends.
- Use TensorBoard's sidebar regex filter to focus on specific projects or experiments.

### View local cache offline

```bash
lab-tensorboard --offline
```

### One-shot sync (scripts and agents)

```bash
lab-tensorboard sync [--duration 8m] [--session <id>] [--json]
```

## Development & Tests

```bash
python3 -m unittest discover -s tests -v
```
