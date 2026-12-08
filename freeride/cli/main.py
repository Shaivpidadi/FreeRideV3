"""freeride — Free-AI gateway CLI.

Dispatches v2-parity subcommands (list, switch, auto, status, …) to
the v2compat package, and gateway commands (serve, run, bind, doctor,
keys, …) to their dedicated modules.
"""

from __future__ import annotations

import argparse
import sys

from freeride import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="freeride",
        description="Free-AI gateway: OpenAI-compatible local proxy across free-tier providers.",
    )
    parser.add_argument("--version", action="version", version=f"freeride {__version__}")

    sub = parser.add_subparsers(dest="command", help="Available commands")

    # ---- v2-parity commands ------------------------------------------------
    p_list = sub.add_parser("list", help="List available free models (v2 behavior)")
    p_list.add_argument("--limit", "-n", type=int, default=15)
    p_list.add_argument("--refresh", "-r", action="store_true",
                        help="Force refresh from API (ignore cache)")

    p_switch = sub.add_parser("switch", help="Switch to a specific model (v2 behavior)")
    p_switch.add_argument("model", help="Model ID to switch to")
    p_switch.add_argument("--fallback-only", "-f", action="store_true",
                          help="Add to fallbacks only, don't change primary")
    p_switch.add_argument("--no-fallbacks", action="store_true",
                          help="Don't configure fallback models")
    p_switch.add_argument("--setup-auth", action="store_true",
                          help="Also set up OpenRouter auth profile")

    p_auto = sub.add_parser("auto", help="Auto-select best free model (v2 behavior)")
    p_auto.add_argument("--fallback-count", "-c", type=int, default=5)
    p_auto.add_argument("--fallback-only", "-f", action="store_true")
    p_auto.add_argument("--setup-auth", action="store_true")

    sub.add_parser("status", help="Show current configuration (v2 behavior)")
    sub.add_parser("refresh", help="Refresh model cache (v2 behavior)")

    p_fb = sub.add_parser("fallbacks", help="Configure fallback models (v2 behavior)")
    p_fb.add_argument("--count", "-c", type=int, default=5)

    p_rot = sub.add_parser("rotate", help="Live-test primary; swap if it fails (v2 behavior)")
    p_rot.add_argument("--force", "-f", action="store_true",
                       help="Rotate even if the current primary is healthy")
    p_rot.add_argument("--fallback-count", "-c", type=int, default=5)

    # ---- gateway commands --------------------------------------------------
    p_serve = sub.add_parser("serve", help="Start the FreeRide gateway server")
    p_serve.add_argument("--port", type=int, default=11343)
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--verbose", action="store_true")

    p_run = sub.add_parser(
        "run",
        help="Run a command (e.g. `claude`) with ANTHROPIC_BASE_URL pointed at the gateway",
    )
    p_run.add_argument(
        "--port",
        type=int,
        default=11343,
        help="Gateway port to use (default: 11343). Ignored if --gateway-url is set.",
    )
    p_run.add_argument(
        "--gateway-url",
        default=None,
        help="Gateway base URL without /v1 suffix (default: http://localhost:<port>).",
    )
    p_run.add_argument(
        "--no-autospawn",
        action="store_true",
        help="Fail if the gateway isn't running instead of starting one in the background.",
    )
    p_run.add_argument(
        "command_argv",
        nargs=argparse.REMAINDER,
        help="The command to run, with arguments. Everything after `run` is passed through.",
    )

    p_bind = sub.add_parser("bind", help="Configure an agent to use the gateway")
    p_bind.add_argument("agent", choices=["fx", "openclaw", "aider", "continue", "hermes", "opencode"])
    p_bind.add_argument("--gateway-url", default="http://localhost:11343/v1")
    p_bind.add_argument(
        "--scope",
        choices=["home", "cwd", "git"],
        default="home",
        help="Aider only: which config-file scope to write (default: home)",
    )

    p_catalog = sub.add_parser("catalog", help="The live model catalog (fetched from the catalog service)")
    p_catalog.add_argument("action", choices=["status", "refresh"], nargs="?", default="status")

    p_daemon = sub.add_parser("daemon", help="Keep the gateway running under launchd / systemd")
    p_daemon.add_argument("action", choices=["install", "start", "stop", "restart", "status", "uninstall"])
    p_daemon.add_argument("--port", type=int, default=11343)

    p_tel = sub.add_parser("telemetry", help="Manage telemetry beacon (Phase 5)")
    p_tel.add_argument("state", nargs="?", choices=["on", "off"])

    p_watch = sub.add_parser(
        "watch",
        help="Tail live failover events from a running gateway (~/.freeride/events.jsonl)",
    )
    p_watch.add_argument(
        "--since-start",
        action="store_true",
        help="Replay all existing events before tailing new ones",
    )
    p_watch.add_argument(
        "--no-color", action="store_true", help="Disable ANSI color output"
    )

    p_bench = sub.add_parser(
        "bench",
        help="Per-provider latency comparison via the running gateway",
    )
    p_bench.add_argument(
        "--url",
        default="http://localhost:11343/v1",
        help="Gateway base URL (default: http://localhost:11343/v1)",
    )
    p_bench.add_argument(
        "--n",
        type=int,
        default=3,
        help="Requests per provider (default: 3)",
    )
    p_bench.add_argument(
        "--model",
        default="openrouter/free",
        help="Model id to ask each provider for (default: openrouter/free)",
    )
    p_bench.add_argument(
        "--prompt",
        default=None,
        help="Override the test prompt (default: 'Reply with exactly one word: hi.')",
    )
    p_bench.add_argument(
        "--sequential",
        action="store_true",
        help=(
            "Probe providers serially instead of in parallel. Slower but "
            "isolates per-provider latency from local-resource contention."
        ),
    )
    p_bench.add_argument("--no-color", action="store_true")

    p_reload = sub.add_parser(
        "reload",
        help="Reload providers from env vars on a running gateway (no restart)",
    )
    p_reload.add_argument(
        "--url",
        default="http://localhost:11343/v1",
        help="Gateway base URL (default: http://localhost:11343/v1)",
    )

    p_providers = sub.add_parser(
        "providers",
        help="Show live provider health from a running gateway",
    )
    p_providers.add_argument(
        "--url",
        default="http://localhost:11343/v1",
        help="Gateway base URL (default: http://localhost:11343/v1)",
    )
    p_providers.add_argument("--no-color", action="store_true")

    p_doctor = sub.add_parser(
        "doctor",
        help="Diagnose common setup issues (env vars, PATH, port, gateway reachability)",
    )
    p_doctor.add_argument("--no-color", action="store_true")
    p_doctor.add_argument(
        "--claude-code",
        action="store_true",
        help="Also probe the Claude Code integration "
        "(ANTHROPIC_BASE_URL, routing decision, free-route live probe)",
    )
    p_doctor.add_argument(
        "--port",
        type=int,
        default=11343,
        help="Gateway port to probe (default: 11343)",
    )

    p_audit = sub.add_parser(
        "audit-models",
        help="Probe every catalog model and persist a per-(provider, model) "
             "health verdict — feeds smart-routing so model='auto' can skip "
             "broken/exhausted ids without paying the failover cost",
    )
    p_audit.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Probe concurrency (default: 4). Higher = faster, but may "
             "trip per-provider rate limits.",
    )
    p_audit.add_argument(
        "--provider",
        default=None,
        help="Restrict to a single provider name (e.g. cerebras). Default: "
             "all configured providers. Existing cache for other providers "
             "is preserved.",
    )
    p_audit.add_argument(
        "--export",
        default=None,
        metavar="PATH",
        help="Also write the audit as a live-catalog artifact (JSON) to PATH",
    )
    p_audit.add_argument(
        "--publish",
        action="store_true",
        help="Publish the artifact to the catalog service (needs FREERIDE_ADMIN_TOKEN)",
    )
    p_audit.add_argument(
        "--promos",
        default=None,
        metavar="PATH",
        help="promos.json with limited-time free models to include in the artifact "
             "(see docs/providers/promos.md); expired rows are dropped",
    )
    p_audit.add_argument(
        "--quiet",
        action="store_true",
        help="Only print the final summary line; suppress per-model rows",
    )
    p_audit.add_argument("--no-color", action="store_true")

    p_upgrade = sub.add_parser(
        "upgrade",
        help="Bump installed freeride-gateway to the latest PyPI release",
    )
    p_upgrade.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the command that would run, don't execute it",
    )

    p_init = sub.add_parser(
        "init",
        help="Interactive setup wizard: collects provider keys, writes .env",
    )
    p_init.add_argument(
        "--out",
        default=None,
        help="Where to write the .env file (default: ~/.freeride/.env)",
    )
    p_init.add_argument(
        "--open-browser",
        action="store_true",
        help="Open each provider's signup URL in your default browser",
    )

    p_keys = sub.add_parser(
        "keys",
        help="Show which provider keys are available vs cooling",
    )
    p_keys.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Show per-key breakdown with remaining cooldown",
    )
    p_keys.add_argument("--no-color", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    # Show the telemetry disclosure banner BEFORE argparse runs.
    # argparse handles `--help` and `--version` by writing to stdout and
    # calling sys.exit() — anything we do after parse_args() never runs
    # for those flag invocations. So the banner check must happen up
    # front, gated only on "is the user explicitly managing telemetry?"
    # which we detect from argv directly.
    raw_argv = argv if argv is not None else sys.argv[1:]
    if not (raw_argv and raw_argv[0] == "telemetry"):
        from freeride.core.telemetry import show_disclosure_banner_once

        show_disclosure_banner_once()

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        return 0

    # v2-parity dispatch
    if args.command in {"list", "switch", "auto", "status", "refresh", "fallbacks", "rotate"}:
        from freeride.core.dotenv import load_dotenv_into_environ
        from freeride.v2compat import commands as cmd

        # Same key source as `serve` and `doctor`: OS env first, then
        # ~/.freeride/.env to fill the gaps. Without this `status` said
        # "NOT SET" for keys the running gateway was using (#13).
        load_dotenv_into_environ()
        handler = getattr(cmd, f"cmd_{args.command}")
        handler(args)
        return 0

    if args.command == "serve":
        from freeride.cli.cmd_serve import cmd_serve

        return cmd_serve(args)

    if args.command == "run":
        from freeride.cli.cmd_run import cmd_run

        return cmd_run(args)

    if args.command == "bind":
        from freeride.cli.cmd_bind import cmd_bind

        return cmd_bind(args)

    if args.command == "catalog":
        from freeride.cli.cmd_catalog import cmd_catalog

        return cmd_catalog(args)

    if args.command == "daemon":
        from freeride.cli.cmd_daemon import cmd_daemon

        return cmd_daemon(args)

    if args.command == "telemetry":
        from freeride.cli.cmd_telemetry import cmd_telemetry

        return cmd_telemetry(args)

    if args.command == "watch":
        from freeride.cli.cmd_watch import cmd_watch

        return cmd_watch(args)

    if args.command == "bench":
        from freeride.cli.cmd_bench import cmd_bench

        return cmd_bench(args)

    if args.command == "reload":
        from freeride.cli.cmd_reload import cmd_reload

        return cmd_reload(args)

    if args.command == "providers":
        from freeride.cli.cmd_providers import cmd_providers

        return cmd_providers(args)

    if args.command == "doctor":
        from freeride.cli.cmd_doctor import cmd_doctor

        return cmd_doctor(args)

    if args.command == "audit-models":
        from freeride.cli.cmd_audit_models import cmd_audit_models

        return cmd_audit_models(args)

    if args.command == "upgrade":
        from freeride.cli.cmd_upgrade import cmd_upgrade

        return cmd_upgrade(args)

    if args.command == "init":
        from freeride.cli.cmd_init import cmd_init

        return cmd_init(args)

    if args.command == "keys":
        from freeride.cli.cmd_keys import cmd_keys

        return cmd_keys(args)

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
