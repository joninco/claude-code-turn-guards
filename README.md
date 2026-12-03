# Claude Code Turn Guards

Turn Guards helps Claude Code recover when a response repeats itself or stops before the work is complete. It preserves the native session transcript and records the reason for each intervention.

| Guard | When it acts |
| --- | --- |
| Loop | Interrupts a qualifying pattern of repeated visible text and requests one correction. |
| Stall | Asks Claude to finish a response that ends abruptly or to issue a real tool call after printing call syntax as prose. |
| Stop | Continues a verified open task when Claude stops early. An unrelated user prompt leaves stale tasks alone. |

## Install

The qualified host is **Claude Code 2.1.332 on Linux**. Put Python 3 and Node.js on your `PATH`. The release was tested with Python 3.12 and Node.js 22.

```sh
claude plugin install turn-guards --marketplace joninco/claude-code-turn-guards
```

Start a new Claude Code session and run `/turn-guards status`. It displays the three switches, recovery counts, and the last halt reason without making a model request. Each switch applies to the current session. For example, `/turn-guards stop off` disables automatic task continuation and `/turn-guards stop on` enables it again.

## Use for one session

Download the plugin ZIP and load it directly. [Download turn-guards 0.1.0](https://github.com/joninco/claude-code-turn-guards/releases/download/v0.1.0/turn-guards-0.1.0.zip)

```sh
claude --plugin-dir ./turn-guards-0.1.0.zip
```

To load a source checkout, run `claude --plugin-dir ./plugins/turn-guards` from the repository root.

## Verification

Stock Claude Code and a scripted loopback Messages provider exercised 61 installed cases and 46 control cases. The detector identified all three scripted loops and triggered on none of 52 genuine clean samples. Severe-loop recall on real failures and live provider signature validation remain unmeasured. The operator guide lists the commands for reproducing the public checks. [Operator guide](plugins/turn-guards/README.md) · [Qualification record](plugins/turn-guards/qualification/coverage.json)

## License

[MIT](LICENSE)
