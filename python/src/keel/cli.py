"""Keel CLI.

M5 surface (what a normal user sees):

    keel run <script.py>      # run in sandbox, auto-accelerate, 4-line summary
    keel build <script.py>    # analyze + precompile + plain-language report (+ --fix AI loop)
    keel optimize <script.py> # multi-round AI optimize loop (prompt-only without --agent-cmd)
    keel bench                # benchmark suite + performance regression gate (CI)
    keel bench --workloads    # end-to-end workload suite (whole-process wall clock)
    keel internal ...         # AI / acceptance pipeline (manifest, evidence, agent)

Legacy top-level `manifest` / `evidence` / `agent` still work (argv is rewritten
to `internal ...`) so existing scripts and tests keep working.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__

STAGE = "M13 (Host + Core-1 double-layer architecture, project/service runtime, AI workflow) — complete (v0.20.0)"
INTERNAL_COMMANDS = ("manifest", "evidence", "agent")
# Mirrors evidence.SPEEDUP_THRESHOLD (kept local so `keel run/build` do not
# import the heavy internal evidence/agent stack at startup).
_SPEEDUP_THRESHOLD = 1.2

DOCS = ["VISION.md", "ARCHITECTURE.md", "PLAN.md", "PLAN_M5.md", "PLAN_M6.md", "PLAN_M7.md", "DECISIONS.md"]


def _repo_root() -> Path:
    # python/src/keel/cli.py -> repo root is 3 levels up from this file
    return Path(__file__).resolve().parents[3]


def _docs_dir() -> Path:
    return _repo_root() / "docs"


def cmd_status(_: argparse.Namespace) -> int:
    docs = _docs_dir()
    print(f"keel {__version__}")
    print(f"stage: {STAGE}")
    print(f"docs:  {docs}")
    for name in DOCS:
        path = docs / name
        print(f"  [{'x' if path.exists() else ' '}] {name}")
    print()
    print("Core-1 主入口（受限核心语言 -> 本机机器码，AI 生成优先）:")
    print("  keel core check <file.py> [--json]")
    print("  keel core build <file.py> [--out DIR]")
    print("  keel core run <file.py> [--out DIR] [--verbose]")
    print("  keel core migrate <file.py> --function NAME [--out DIR] [--apply]")
    print("可选兼容（普通 Python 热点加速；仅非 Core-1 文件自动回退此路径）:")
    print("  keel run  <script.py> [--out DIR] [--verbose]")
    print("  keel build <script.py> [--out DIR] [--fix] [--agent-cmd CMD]")
    print("  keel optimize <script.py> [--out DIR] [--agent-cmd CMD] [--rounds N] [--json]")
    print("工具: `keel doctor [--aot DIR]` | `keel bench [...]` | `keel internal manifest|evidence|agent ...`")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    from .doctor import render_doctor, run_doctor

    result = run_doctor(aot_dir=getattr(args, "aot", None))
    sys.stdout.write(render_doctor(result))
    return 0 if result.get("ok") else 1


def cmd_plan(_: argparse.Namespace) -> int:
    plan = _docs_dir() / "PLAN.md"
    if not plan.exists():
        print(f"plan not found: {plan}", file=sys.stderr)
        return 1
    print(plan.read_text(encoding="utf-8"))
    return 0


def cmd_core_check(args: argparse.Namespace) -> int:
    from .corelang import check_file, render_result

    path = Path(args.file)
    if not path.is_file():
        print(f"keel core check: 文件不存在: {path}", file=sys.stderr)
        return 2
    try:
        diagnostics = check_file(path)
    except OSError as exc:
        print(f"keel core check: 无法读取 {path}: {exc}", file=sys.stderr)
        return 2
    sys.stdout.write(render_result(path, diagnostics, as_json=bool(args.json)) + "\n")
    sys.stdout.flush()
    return 0 if not diagnostics else 1


def cmd_core_migrate(args: argparse.Namespace) -> int:
    from .corelang.migrate import run_migrate_file

    path = Path(args.file)
    if not path.is_file():
        print(f"keel core migrate: 文件不存在: {path}", file=sys.stderr)
        return 2
    payload = run_migrate_file(
        path,
        args.function,
        out_dir=getattr(args, "out", None),
        apply=bool(getattr(args, "apply", False)),
    )
    if args.json:
        json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
        return 0 if payload.get("ok") else 1
    if payload.get("ok"):
        if payload.get("output"):
            print(f"已写出 Core-1 候选：{payload['output']}")
        if payload.get("applied"):
            print(f"已写回源文件；备份：{payload.get('backup')}；差异：{payload.get('diff_path')}")
        print(payload.get("candidate") or "")
        return 0
    print(f"keel core migrate: 无法迁移 `{args.function}`（{path.name}）", file=sys.stderr)
    for item in payload.get("unsupported") or []:
        line = item.get("line", 1)
        print(f"  - 第 {line} 行：{item.get('reason')} 建议：{item.get('hint')}", file=sys.stderr)
    for reason in payload.get("reasons") or []:
        print(f"  - {reason}", file=sys.stderr)
    return 1


def _core_validate_for_exec(args: argparse.Namespace, command: str) -> int | None:
    from .corelang import check_file, render_result

    path = Path(args.file)
    if not path.is_file():
        print(f"keel core {command}: 文件不存在: {path}", file=sys.stderr)
        return 2
    try:
        diagnostics = check_file(path)
    except OSError as exc:
        print(f"keel core {command}: 无法读取 {path}: {exc}", file=sys.stderr)
        return 2
    if diagnostics:
        print(f"keel core {command}: {path.name} 不是合法 Core-1 文件，未执行/未编译。")
        sys.stdout.write(render_result(path, diagnostics, as_json=False) + "\n")
        sys.stdout.flush()
        return 1
    return None


def cmd_core_run(args: argparse.Namespace) -> int:
    failed = _core_validate_for_exec(args, "run")
    if failed is not None:
        return failed
    run_args = argparse.Namespace(
        script=args.file,
        out=getattr(args, "out", None),
        verbose=bool(getattr(args, "verbose", False)),
        aot=None,
        no_aot=False,
        profile_startup=False,
        observe_lib=None,
        network=getattr(args, "network", None),
        workspace=getattr(args, "workspace", None),
        long_running=bool(getattr(args, "long_running", False)),
        wall_ms=getattr(args, "wall_ms", None),
        cpu_ms=getattr(args, "cpu_ms", None),
        mem_mb=getattr(args, "mem_mb", None),
    )
    return cmd_run(run_args)


def _project_policy(args: argparse.Namespace):
    from .policy import Policy

    kwargs = {}
    for attr in ("network", "workspace", "wall_ms", "cpu_ms", "mem_mb"):
        value = getattr(args, attr, None)
        if value is not None:
            kwargs[attr] = value
    if getattr(args, "long_running", False):
        kwargs["long_running"] = True
    kwargs.update(_capability_kwargs(args))
    return Policy(**kwargs)


def _print_project_error(exc) -> int:
    print(f"{exc.code}: {exc.message}", file=sys.stderr)
    if getattr(exc, "hint", ""):
        print(f"改法: {exc.hint}", file=sys.stderr)
    return 2


def cmd_project_run(args: argparse.Namespace) -> int:
    from .project import ProjectError, run_project

    try:
        result = run_project(
            args.dir or ".",
            args=list(getattr(args, "args", []) or []),
            policy=_project_policy(args),
            kernel=getattr(args, "kernel", None),
        )
    except ProjectError as exc:
        return _print_project_error(exc)
    if result.stdout:
        sys.stdout.write(result.stdout)
        sys.stdout.flush()
    if result.stderr:
        sys.stderr.write(result.stderr)
        sys.stderr.flush()
    return int(result.exit_code)


def cmd_project_test(args: argparse.Namespace) -> int:
    from .project import ProjectError, test_project

    try:
        result = test_project(
            args.dir or ".",
            policy=_project_policy(args),
        )
    except ProjectError as exc:
        return _print_project_error(exc)
    if result.stdout:
        sys.stdout.write(result.stdout)
        sys.stdout.flush()
    if result.stderr:
        sys.stderr.write(result.stderr)
        sys.stderr.flush()
    return int(result.exit_code)


def _print_service_error(exc) -> int:
    print(f"{exc.code}: {exc.message}", file=sys.stderr)
    if getattr(exc, "hint", ""):
        print(f"改法: {exc.hint}", file=sys.stderr)
    return 2


def _service_health_spec(args: argparse.Namespace):
    import shlex

    if getattr(args, "health_url", None):
        return {"type": "http", "url": args.health_url}
    if getattr(args, "health_tcp", None):
        return {"type": "tcp", "address": args.health_tcp}
    if getattr(args, "health_command", None):
        return {"type": "command", "command": shlex.split(args.health_command)}
    return None


def _service_human_summary(state: dict) -> str:
    return (
        f"服务 {state.get('name')}：{state.get('status')}，PID {state.get('pid')}，"
        f"端口 {state.get('port')}，退出码 {state.get('exit_code')}，"
        f"自动重启 {state.get('restart_count', 0)} 次"
    )


def cmd_service_start(args: argparse.Namespace) -> int:
    from .project import ProjectError
    from .service import ServiceError, start_service

    forwarded = list(getattr(args, "service_args", []) or [])
    if forwarded and forwarded[0] == "--":
        forwarded = forwarded[1:]
    try:
        state = start_service(
            args.dir or ".",
            name=args.name,
            port=int(args.port),
            network=args.network,
            workspace=args.workspace,
            health_spec=_service_health_spec(args),
            health_interval_ms=int(args.health_interval_ms),
            start_timeout_ms=int(args.start_timeout_ms),
            graceful_timeout_ms=int(args.graceful_timeout_ms),
            restart_policy=args.restart_policy,
            max_restarts=int(args.max_restarts),
            log_max_bytes=int(args.log_max_bytes),
            log_backups=int(args.log_backups),
            wall_ms=getattr(args, "wall_ms", None),
            mem_mb=getattr(args, "mem_mb", None),
            args=forwarded,
            read_paths=tuple(getattr(args, "allow_read", None) or ()),
            write_paths=tuple(getattr(args, "allow_write", None) or ()),
            network_targets=tuple(getattr(args, "network_target", None) or ()),
            ports=tuple(getattr(args, "allow_port", None) or ()),
            subprocess=getattr(args, "subprocess", None) or "deny",
            dependency_sources=tuple(getattr(args, "dependency_source", None) or ("local",)),
        )
    except (ServiceError, ProjectError) as exc:
        return _print_service_error(exc)
    if args.json:
        print(json.dumps(state, ensure_ascii=False))
    else:
        print(_service_human_summary(state))
    return 0


def cmd_service_status(args: argparse.Namespace) -> int:
    from .project import ProjectError
    from .service import ServiceError, status_service

    try:
        state = status_service(args.dir or ".", args.name)
    except (ServiceError, ProjectError) as exc:
        return _print_service_error(exc)
    if args.json:
        print(json.dumps(state, ensure_ascii=False))
    else:
        print(_service_human_summary(state))
    return 0


def cmd_service_stop(args: argparse.Namespace) -> int:
    from .project import ProjectError
    from .service import ServiceError, stop_service

    try:
        state = stop_service(
            args.dir or ".",
            args.name,
            timeout_ms=args.timeout_ms,
        )
    except (ServiceError, ProjectError) as exc:
        return _print_service_error(exc)
    if args.json:
        print(json.dumps(state, ensure_ascii=False))
    else:
        print(_service_human_summary(state))
    return 0


def cmd_service_restart(args: argparse.Namespace) -> int:
    from .project import ProjectError
    from .service import ServiceError, restart_service

    try:
        state = restart_service(args.dir or ".", args.name)
    except (ServiceError, ProjectError) as exc:
        return _print_service_error(exc)
    if args.json:
        print(json.dumps(state, ensure_ascii=False))
    else:
        print(_service_human_summary(state))
    return 0


def cmd_service_logs(args: argparse.Namespace) -> int:
    from .project import ProjectError
    from .service import ServiceError, read_logs

    try:
        payload = read_logs(args.dir or ".", args.name, lines=int(args.lines))
    except (ServiceError, ProjectError) as exc:
        return _print_service_error(exc)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        for line in payload["lines"]:
            print(line)
    return 0


def cmd_service_health(args: argparse.Namespace) -> int:
    from .project import ProjectError
    from .service import ServiceError, health_service

    try:
        payload = health_service(args.dir or ".", args.name, timeout_ms=int(args.timeout_ms))
    except (ServiceError, ProjectError) as exc:
        return _print_service_error(exc)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(
            f"服务 {payload.get('name')} 健康检查：{payload.get('status')}"
            f"（ok={payload.get('ok')}，耗时 {payload.get('latency_ms')} ms）"
        )
    return 0 if payload.get("ok") else 1


def cmd_project_build(args: argparse.Namespace) -> int:
    from .project import ProjectError, build_project

    try:
        result = build_project(
            args.dir or ".",
            out_dir=args.out,
            clean=bool(args.clean),
        )
    except ProjectError as exc:
        if args.json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "code": exc.code,
                        "message": exc.message,
                        "hint": exc.hint,
                        "kernel": exc.kernel,
                        "source": exc.source,
                    },
                    ensure_ascii=False,
                )
            )
        else:
            print(f"{exc.code}: {exc.message}", file=sys.stderr)
            if exc.hint:
                print(f"改法: {exc.hint}", file=sys.stderr)
        return 2
    payload = result.to_dict()
    if args.json:
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    print(f"项目 {result.project.name} 构建完成：{len(result.kernels)} 个内核 -> {result.build_dir}")
    for kernel in result.kernels:
        print(
            f"  - {kernel.name} [{kernel.cache_status}] {kernel.source.name} "
            f"-> {Path(kernel.manifest_path).parent}"
        )
    return 0


def cmd_core_build(args: argparse.Namespace) -> int:
    failed = _core_validate_for_exec(args, "build")
    if failed is not None:
        return failed
    if getattr(args, "emit_lib", None):
        from .corelang import NativeCompileError, compile_core_library

        try:
            source = Path(args.file).read_text(encoding="utf-8")
            artifact = compile_core_library(
                source,
                filename=str(args.file),
                out_dir=args.emit_lib,
            )
        except (OSError, NativeCompileError) as exc:
            print(f"keel core build --emit-lib 失败：{exc}", file=sys.stderr)
            return 1
        print(f"Core-1 ABI 共享库已构建：{artifact.library_path}")
        print(f"头文件：{artifact.header_path}")
        print(f"Manifest：{artifact.manifest_path}")
        return 0
    build_args = argparse.Namespace(
        script=args.file,
        out=getattr(args, "out", None),
        verbose=bool(getattr(args, "verbose", False)),
        network=getattr(args, "network", None),
        workspace=getattr(args, "workspace", None),
        long_running=bool(getattr(args, "long_running", False)),
        wall_ms=getattr(args, "wall_ms", None),
        cpu_ms=getattr(args, "cpu_ms", None),
        mem_mb=getattr(args, "mem_mb", None),
        aot=None,
        fix=False,
        agent_cmd=None,
        tests=None,
        auto=False,
    )
    return cmd_build(build_args)


def _capability_kwargs(args: argparse.Namespace):
    kwargs = {}
    network_targets = tuple(getattr(args, "network_target", None) or ())
    ports = tuple(getattr(args, "allow_port", None) or ())
    read_paths = tuple(getattr(args, "allow_read", None) or ())
    write_paths = tuple(getattr(args, "allow_write", None) or ())
    subprocess = getattr(args, "subprocess", None)
    if read_paths:
        kwargs["read_paths"] = read_paths
    if write_paths:
        kwargs["write_paths"] = write_paths
    if network_targets:
        kwargs["network_targets"] = network_targets
    if ports:
        kwargs["ports"] = ports
    if subprocess is not None:
        kwargs["subprocess"] = subprocess
    return kwargs


def _policy_from_args(args: argparse.Namespace):
    from .policy import Policy

    network = getattr(args, "network", None) or "deny"
    workspace = getattr(args, "workspace", None) or "ro"
    long_running = bool(getattr(args, "long_running", False))
    wall_ms = getattr(args, "wall_ms", None)
    cpu_ms = getattr(args, "cpu_ms", None)
    mem_mb = getattr(args, "mem_mb", None)
    capabilities = _capability_kwargs(args)
    if long_running and wall_ms is None and cpu_ms is None:
        base = Policy(network=network, workspace=workspace, long_running=True, **capabilities)
        return base.with_quota(mem_mb=mem_mb)
    if long_running:
        # Explicit --wall-ms/--cpu-ms can still cap a long-running profile;
        # any side left unspecified stays unlimited.
        return Policy(
            network=network,
            workspace=workspace,
            wall_ms=wall_ms,
            cpu_ms=cpu_ms,
            mem_mb=512 if mem_mb is None else mem_mb,
            **capabilities,
        )
    return Policy(network=network, workspace=workspace, **capabilities).with_quota(
        wall_ms=wall_ms,
        cpu_ms=cpu_ms,
        mem_mb=mem_mb,
    )


def cmd_run(args: argparse.Namespace) -> int:
    try:
        policy = _policy_from_args(args)
    except ValueError as exc:
        print(f"keel run: invalid policy: {exc}", file=sys.stderr)
        return 2
    from .runner import run_script

    try:
        result = run_script(
            args.script,
            policy=policy,
            out_dir=args.out,
            aot_dir=getattr(args, "aot", None),
            no_aot=bool(getattr(args, "no_aot", False)),
            profile_startup=bool(getattr(args, "profile_startup", False)),
            observe_libs=getattr(args, "observe_lib", None),
        )
    except FileNotFoundError:
        print(f"keel run: file not found: {args.script}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"keel run: {exc}", file=sys.stderr)
        return 2
    sys.stdout.flush()
    print(result.verbose_summary if args.verbose else result.summary)
    rec = result.record
    aot_info = rec.get("aot")
    if isinstance(aot_info, dict) and not aot_info.get("hit"):
        print(f"AOT 未使用：{aot_info.get('reason')}")
    profile = rec.get("startup_profile")
    if isinstance(profile, dict):
        print(
            "启动剖析："
            f"python_boot={profile.get('python_boot')}ms "
            f"import={profile.get('import')}ms "
            f"sandbox={profile.get('sandbox')}ms "
            f"profile_or_cache={profile.get('profile_or_cache')}ms "
            f"compile={profile.get('compile')}ms "
            f"script={profile.get('script')}ms "
            f"total={profile.get('total')}ms"
        )
    sys.stdout.flush()
    return result.exit_code


def cmd_build(args: argparse.Namespace) -> int:
    try:
        policy = _policy_from_args(args)
    except ValueError as exc:
        print(f"keel build: invalid policy: {exc}", file=sys.stderr)
        return 2
    from .report import render_build_summary
    from .runner import run_script

    try:
        result = run_script(
            args.script,
            policy=policy,
            out_dir=args.out,
            force_profile=True,
            observe_libs=getattr(args, "observe_lib", None),
        )
    except FileNotFoundError:
        print(f"keel build: file not found: {args.script}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"keel build: {exc}", file=sys.stderr)
        return 2
    artifacts = result.record.get("artifacts") or []
    report_path = Path(artifacts[0]) if artifacts else Path("report.md")
    records_path = report_path.parent / "runs.jsonl"
    sys.stdout.flush()
    print(
        render_build_summary(result.record, report_path=report_path, record_path=records_path)
    )
    sys.stdout.flush()
    if getattr(args, "aot", None):
        try:
            from . import aot as aot_layer

            info = aot_layer.export_aot(
                Path.cwd().resolve(), args.aot, result.record
            )
            print(
                f"keel aot: 已导出 {info.get('entries')} 个已验证内核到 {info.get('manifest')}"
            )
            if not info.get("entries"):
                print("keel aot: 没有可导出的已验证内核（先确认本次 build 已编译热点）")
        except Exception as exc:  # AOT export failure must not hide build result
            print(f"keel aot: 导出失败：{type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        sys.stdout.flush()
    if getattr(args, "fix", False) or getattr(args, "agent_cmd", None):
        from . import fixer

        workspace = Path.cwd().resolve()
        script_path = Path(args.script)
        if not script_path.is_absolute():
            script_path = workspace / script_path
        tests = args.tests or fixer.default_tests(workspace, script_path.resolve())
        fix = fixer.run_fix(
            result.record,
            script=args.script,
            report_path=report_path,
            out_dir=report_path.parent,
            agent_cmd=args.agent_cmd,
            auto=bool(getattr(args, "auto", False)),
            tests=tests,
        )
        fixer.append_report_section(report_path, fix)
        (report_path.parent / "fix.json").write_text(
            json.dumps(fix, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
        )
        print(fixer.render_fix_summary(fix))
        sys.stdout.flush()
        if fix.get("status") == "prompt_ready":
            return 0 if result.record.get("status") == "ok" else 1
        if not fixer.is_accepted(fix):
            return 1
    return 0 if result.record.get("status") == "ok" else 1


def cmd_optimize(args: argparse.Namespace) -> int:
    from . import optimize

    rounds = int(getattr(args, "rounds", optimize.DEFAULT_ROUNDS))
    if rounds < 1 or rounds > optimize.MAX_ROUNDS:
        print(
            f"keel optimize: --rounds must be between 1 and {optimize.MAX_ROUNDS}",
            file=sys.stderr,
        )
        return 2
    try:
        policy = _policy_from_args(args)
    except ValueError as exc:
        print(f"keel optimize: invalid policy: {exc}", file=sys.stderr)
        return 2
    out_dir = Path(args.out) if args.out else (Path.cwd() / "keel-optimize")
    try:
        report = optimize.run_optimize(
            args.script,
            out_dir=out_dir,
            agent_cmd=getattr(args, "agent_cmd", None),
            rounds=rounds,
            tests=getattr(args, "tests", None),
            auto=bool(getattr(args, "auto", False)),
            policy=policy,
        )
    except FileNotFoundError:
        print(f"keel optimize: file not found: {args.script}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print(f"keel optimize: {exc}", file=sys.stderr)
        return 2
    report.setdefault("out_dir", str(out_dir.resolve()))
    if getattr(args, "json", False):
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(optimize.render_summary(report))
    sys.stdout.flush()
    return int(report.get("exit_code", 1))


def cmd_bench(args: argparse.Namespace) -> int:
    from . import bench as bench_layer
    from . import e2e as e2e_layer

    only = None
    if getattr(args, "only", None):
        only = [item.strip() for item in args.only.split(",") if item.strip()]
    workloads = bool(getattr(args, "workloads", False))
    if workloads and args.suite:
        print("keel bench: --workloads and --suite cannot be used together", file=sys.stderr)
        return 2
    if workloads and args.parallel:
        print("keel bench: --parallel is only supported for microbench suite", file=sys.stderr)
        return 2
    try:
        if workloads:
            report = e2e_layer.run_workloads(cases=only)
        else:
            report = bench_layer.run_bench(
                suite_dir=args.suite,
                cases=only,
                parallel=bool(args.parallel),
            )
    except (ValueError, OSError) as exc:
        print(f"keel bench: {exc}", file=sys.stderr)
        return 2
    if args.out:
        try:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            print(f"keel bench: cannot write output: {exc}", file=sys.stderr)
            return 2
    gate_failed = False
    if args.check:
        try:
            baseline = bench_layer.load_json(args.check)
        except (OSError, ValueError) as exc:
            print(f"keel bench: cannot read baseline: {exc}", file=sys.stderr)
            return 2
        if workloads:
            ok, reasons = e2e_layer.evaluate_e2e_gate(report, baseline)
        else:
            ok, reasons = bench_layer.evaluate_gate(report, baseline)
        report["gate"] = {
            "ok": bool(ok),
            "reasons": list(reasons),
            "baseline": str(Path(args.check).resolve()),
        }
        gate_failed = not ok
        if args.out:
            try:
                Path(args.out).write_text(
                    json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
            except OSError as exc:
                print(f"keel bench: cannot write output: {exc}", file=sys.stderr)
                return 2
    if workloads:
        print(e2e_layer.render_summary(report))
    else:
        print(bench_layer.render_summary(report))
    if args.out:
        print(f"报告：{args.out}")
    sys.stdout.flush()
    return 1 if gate_failed else 0


def _cmd_manifest(args: argparse.Namespace) -> int:
    from . import evidence

    try:
        manifest = evidence.write_test_manifest(args.tests, args.out)
    except (ValueError, OSError) as exc:
        print(f"keel manifest: {exc}", file=sys.stderr)
        return 2
    files = manifest.get("files") or {}
    if args.out:
        print(f"wrote test manifest: {args.out} ({len(files)} files)")
    else:
        print(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


def cmd_manifest(args: argparse.Namespace) -> int:
    return _cmd_manifest(args)


def cmd_agent(args: argparse.Namespace) -> int:
    from . import agent as agent_layer

    try:
        result = agent_layer.run_agent(
            args.script,
            mode=args.mode,
            proposal=args.proposal,
            out=args.out,
            tests=args.tests,
        )
    except FileNotFoundError:
        print(f"keel agent: file not found: {args.script}", file=sys.stderr)
        return 2
    except (ValueError, OSError) as exc:
        print(f"keel agent: {exc}", file=sys.stderr)
        return 2
    diagnosis_path = Path(result["diagnosis_path"])
    try:
        print(diagnosis_path.read_text(encoding="utf-8"), end="")
    except OSError:
        pass
    print()
    print(agent_layer.render_summary(result))
    sys.stdout.flush()
    return int(result.get("exit_code", 1))


def cmd_evidence(args: argparse.Namespace) -> int:
    from . import evidence

    shapes = None
    if args.shapes is not None:
        try:
            shapes = json.loads(args.shapes)
        except json.JSONDecodeError as exc:
            print(f"keel evidence: invalid --shapes JSON: {exc}", file=sys.stderr)
            return 2
        if not isinstance(shapes, list):
            print("keel evidence: --shapes must be a JSON list of shape lists", file=sys.stderr)
            return 2
    if args.bench_reps < 1:
        print("keel evidence: --bench-reps must be >= 1", file=sys.stderr)
        return 2
    if args.manual_reps < 1:
        print("keel evidence: --manual-reps must be >= 1", file=sys.stderr)
        return 2
    if args.threshold <= 1.0:
        print("keel evidence: --threshold must be > 1.0", file=sys.stderr)
        return 2
    try:
        bundle = evidence.build_evidence(
            script=args.script,
            tests_dir=args.tests,
            test_manifest=args.test_manifest,
            kernel_path=args.kernel,
            candidate_path=args.candidate,
            function=args.function,
            line=args.line,
            shapes=shapes,
            cache_dir=args.cache_dir,
            bench_reps=args.bench_reps,
            manual_reps=args.manual_reps,
            threshold=args.threshold,
            seed=args.seed,
        )
    except (ValueError, OSError) as exc:
        print(f"keel evidence: {exc}", file=sys.stderr)
        return 2
    markdown = evidence.render_markdown(bundle)
    if args.out:
        out = Path(args.out)
        try:
            out.mkdir(parents=True, exist_ok=True)
            (out / "evidence.json").write_text(
                json.dumps(bundle, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            (out / "evidence.md").write_text(markdown, encoding="utf-8")
        except OSError as exc:
            print(f"keel evidence: cannot write output: {exc}", file=sys.stderr)
            return 2
    print(markdown)
    verdict = bundle.get("verdict")
    return 0 if verdict == "pass" else (3 if verdict == "insufficient_evidence" else 1)


def _add_quota_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--out", help="directory for runs.jsonl, report.md and profile.json")
    parser.add_argument(
        "--wall-ms",
        type=int,
        default=None,
        help="admin/platform wall-clock quota override in ms (default 30000)",
    )
    parser.add_argument(
        "--cpu-ms",
        type=int,
        default=None,
        help="admin/platform CPU quota override in ms (default 10000)",
    )
    parser.add_argument(
        "--mem-mb",
        type=int,
        default=None,
        help="admin/platform memory quota override in MB (default 512)",
    )
    parser.add_argument(
        "--network",
        choices=("deny", "allow"),
        default=None,
        help="explicit network permission (default: deny; allow for crawlers/networked apps)",
    )
    parser.add_argument(
        "--workspace",
        choices=("ro", "rw"),
        default=None,
        help="explicit workspace filesystem permission (default: ro; rw allows project writes)",
    )
    parser.add_argument(
        "--long-running",
        action="store_true",
        help="service mode: no wall/CPU quota (memory quota still applies); e.g. web servers",
    )
    _add_capability_args(parser)


def _add_capability_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--allow-read",
        action="append",
        default=None,
        metavar="PATH",
        help="capability: additional filesystem path allowed for reads (repeatable)",
    )
    parser.add_argument(
        "--allow-write",
        action="append",
        default=None,
        metavar="PATH",
        help="capability: additional filesystem path allowed for writes (repeatable)",
    )
    parser.add_argument(
        "--subprocess",
        choices=("deny", "allow"),
        default=None,
        help="capability: whether the sandboxed process may fork/spawn subprocesses (default: deny)",
    )
    parser.add_argument(
        "--allow-port",
        action="append",
        type=int,
        default=None,
        metavar="PORT",
        help="capability: allowed listen port (repeatable; service runtime admission)",
    )
    parser.add_argument(
        "--network-target",
        action="append",
        default=None,
        metavar="HOST",
        help="capability: allowed network target host (repeatable; service runtime admission)",
    )


def _add_manifest_parser(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p = sub.add_parser(
        "manifest",
        help="record hashes of the existing test files as a test-protection manifest",
    )
    p.add_argument("tests", help="tests directory to hash")
    p.add_argument("--out", help="write the manifest JSON to this file")
    p.set_defaults(func=cmd_manifest)
    return p


def _add_agent_parser(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p = sub.add_parser(
        "agent",
        help="diagnose a run and route an Agent proposal through PR/auto permissions",
    )
    p.add_argument("script", help="baseline Python entry script")
    p.add_argument(
        "--mode",
        choices=("advisory", "pr", "auto"),
        default="pr",
        help="permission mode (default: pr)",
    )
    p.add_argument(
        "--proposal",
        help="Agent proposal JSON (schema keel.m4.proposal.v1); omit for report only",
    )
    p.add_argument("--out", help="directory for diagnosis, evidence, PR and audit artifacts")
    p.add_argument(
        "--tests", help="existing tests directory (default: <script_dir>/tests)"
    )
    p.set_defaults(func=cmd_agent)
    return p


def _add_evidence_parser(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p = sub.add_parser(
        "evidence",
        help="build an EvidenceBundle for a kernel or patch candidate",
    )
    p.add_argument("script", help="baseline Python entry script")
    p.add_argument("--out", help="directory for evidence.json and evidence.md")
    p.add_argument(
        "--tests", help="existing tests directory (default: <script_dir>/tests)"
    )
    p.add_argument(
        "--test-manifest",
        help="test-protection manifest JSON; protected tests must be unmodified",
    )
    source = p.add_mutually_exclusive_group()
    source.add_argument(
        "--kernel",
        help="compiled native kernel to evaluate (default: cached verified kernel for the script)",
    )
    source.add_argument(
        "--candidate",
        help="candidate Python file defining the replacement function to compare vs baseline",
    )
    p.add_argument("--function", help="function name (default: from the cached plan)")
    p.add_argument("--line", type=int, help="function definition line")
    p.add_argument(
        "--shapes",
        help="JSON list of input shapes, e.g. '[[200000],[200000]]'",
    )
    p.add_argument("--cache-dir", help="override the kernel cache directory")
    p.add_argument("--bench-reps", type=int, default=7, help="benchmark repetitions")
    p.add_argument(
        "--manual-reps", type=int, default=9, help="independent manual benchmark repetitions"
    )
    p.add_argument(
        "--threshold", type=float, default=_SPEEDUP_THRESHOLD, help="required speedup"
    )
    p.add_argument("--seed", type=int, default=7, help="deterministic input seed")
    p.set_defaults(func=cmd_evidence)
    return p


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="keel",
        description="Keel: run and accelerate ordinary Python (keel run / keel build)",
    )
    parser.add_argument("--version", action="version", version=f"keel {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="show version and the main commands")
    p_status.set_defaults(func=cmd_status)

    p_doctor = sub.add_parser(
        "doctor", help="self-diagnose Python/platform/compiler/cache/sandbox/AOT (JSON output)"
    )
    p_doctor.add_argument(
        "--aot", help="check this exported AOT directory (or KEEL_AOT_DIR)"
    )
    p_doctor.set_defaults(func=cmd_doctor)

    p_plan = sub.add_parser("plan", help="print the current plan")
    p_plan.set_defaults(func=cmd_plan)

    p_core = sub.add_parser(
        "core", help="Core-1 main entry: check/build/run/migrate a limited core language file"
    )
    core_sub = p_core.add_subparsers(dest="core_command", required=True)
    p_core_check = core_sub.add_parser(
        "check", help="validate a file against the Core-1 v0 syntax subset (static only)"
    )
    p_core_check.add_argument("file", help="Core-1 candidate Python file")
    p_core_check.add_argument(
        "--json", action="store_true", help="emit JSON report (keel.m9.corecheck.v1)"
    )
    p_core_check.set_defaults(func=cmd_core_check)
    p_core_migrate = core_sub.add_parser(
        "migrate",
        help="translate one typed Python pure function to a Core-1 candidate",
    )
    p_core_migrate.add_argument("file", help="original Python file")
    p_core_migrate.add_argument("--function", required=True, help="top-level pure function name")
    p_core_migrate.add_argument("--json", action="store_true", help="emit JSON report (keel.m9.coremigrate.v1)")
    p_core_migrate.add_argument("--out", default=None, help="directory for the generated Core-1 candidate")
    p_core_migrate.add_argument(
        "--apply",
        action="store_true",
        help="write the candidate back to the source after git-clean/proposal checks (with backup + diff)",
    )
    p_core_migrate.set_defaults(func=cmd_core_migrate)
    p_core_build = core_sub.add_parser(
        "build",
        help="validate, compile to native machine code and cache a Core-1 file",
    )
    p_core_build.add_argument("file", help="Core-1 Python file")
    p_core_build.add_argument("--verbose", action="store_true", help="print detailed build output")
    p_core_build.add_argument(
        "--emit-lib",
        metavar="DIR",
        default=None,
        help="emit a Core-1 C ABI v1 shared library + header + manifest into DIR",
    )
    _add_quota_args(p_core_build)
    p_core_build.set_defaults(func=cmd_core_build)
    p_core_run = core_sub.add_parser(
        "run",
        help="validate and run a Core-1 file as native machine code (explicit Core-1 path)",
    )
    p_core_run.add_argument("file", help="Core-1 Python file")
    p_core_run.add_argument("--verbose", action="store_true", help="print full detail summary")
    _add_quota_args(p_core_run)
    p_core_run.set_defaults(func=cmd_core_run)

    p_run = sub.add_parser(
        "run",
        help="run a Python script in the sandbox (auto-accelerate, 4-line summary)",
    )
    p_run.add_argument("script", help="Python entry script")
    p_run.add_argument(
        "--verbose", action="store_true", help="print the full detail summary"
    )
    p_run.add_argument(
        "--aot",
        help="directory containing an exported keel.m7.aot.v1 kernel cache (or KEEL_AOT_DIR)",
    )
    p_run.add_argument(
        "--no-aot",
        action="store_true",
        help="disable automatic discovery of .keel-aot/ or keel.aot/ (explicit --aot/KEEL_AOT_DIR still applies)",
    )
    p_run.add_argument(
        "--profile-startup",
        action="store_true",
        help="record startup phase timings (also via KEEL_PROFILE_STARTUP=1)",
    )
    p_run.add_argument(
        "--observe-lib",
        action="append",
        default=None,
        metavar="MODULE_OR_FILE",
        help="opt-in read-only observation of third-party module/package or file (repeatable)",
    )
    _add_quota_args(p_run)
    p_run.set_defaults(func=cmd_run)

    p_build = sub.add_parser(
        "build",
        help="analyze hotspots, precompile kernels and write a plain-language report",
    )
    p_build.add_argument("script", help="Python entry script")
    p_build.add_argument(
        "--fix",
        action="store_true",
        help="also prepare an AI fix prompt; with --agent-cmd run it and route the proposal",
    )
    p_build.add_argument(
        "--agent-cmd",
        help="external coding-agent command that returns a proposal JSON (implies --fix)",
    )
    p_build.add_argument(
        "--auto",
        action="store_true",
        help="with --fix: auto-merge low-risk whitelisted proposals that pass evidence",
    )
    p_build.add_argument(
        "--tests", help="existing tests directory (default: workspace/tests or <script_dir>/tests)"
    )
    p_build.add_argument(
        "--aot",
        help="also export verified kernels + keel.m7.aot.v1 manifest into this directory",
    )
    p_build.add_argument(
        "--observe-lib",
        action="append",
        default=None,
        metavar="MODULE_OR_FILE",
        help="opt-in read-only observation of third-party module/package or file (repeatable)",
    )
    _add_quota_args(p_build)
    p_build.set_defaults(func=cmd_build)

    p_optimize = sub.add_parser(
        "optimize",
        help="multi-round AI optimization: write a prompt, run --agent-cmd, gate candidates and keep the fastest",
    )
    p_optimize.add_argument("script", help="Python entry script")
    p_optimize.add_argument(
        "--agent-cmd",
        help="external coding-agent command; receives KEEL_OPTIMIZE_CONTEXT/ROUND/OUT/... env vars",
    )
    p_optimize.add_argument(
        "--rounds",
        type=int,
        default=2,
        help="max optimization rounds (1..5, default 2)",
    )
    p_optimize.add_argument(
        "--tests", help="existing tests directory (default: workspace/tests or <script_dir>/tests)"
    )
    p_optimize.add_argument(
        "--auto",
        action="store_true",
        help="with source candidates: auto-merge low-risk whitelisted changes that pass evidence",
    )
    p_optimize.add_argument(
        "--json", action="store_true", help="print the optimize.json report to stdout"
    )
    _add_quota_args(p_optimize)
    p_optimize.set_defaults(func=cmd_optimize)

    p_bench = sub.add_parser(
        "bench",
        help="run the benchmark suite and check performance regressions (CI)",
    )
    p_bench.add_argument("--suite", help="bench suite directory (default: repo bench/)")
    p_bench.add_argument(
        "--workloads",
        action="store_true",
        help="run the end-to-end workload suite (keel.m7.e2e.v1) instead of microbench cases",
    )
    p_bench.add_argument("--out", help="write the JSON report to this file")
    p_bench.add_argument(
        "--check",
        help="baseline JSON (keel.m6.bench.v1 / keel.m7.e2e.v1); exit 1 if the gate fails",
    )
    p_bench.add_argument(
        "--only", help="comma-separated case ids (default: all five suite cases)"
    )
    p_bench.add_argument(
        "--parallel",
        action="store_true",
        help="allow multi-core kernels (default: single-thread vs clang -O3 reference)",
    )
    p_bench.set_defaults(func=cmd_bench)

    p_project = sub.add_parser(
        "project", help="build/run/test a Keel Host + Core-1 project (keel.json/keel.toml)"
    )
    project_sub = p_project.add_subparsers(dest="project_command", required=True)
    p_project_build = project_sub.add_parser(
        "build", help="discover kernels and build ABI v1 shared libraries with cache"
    )
    p_project_build.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_project_build.add_argument("--out", default=None, help="build output directory (default: <root>/.keel/project-build)")
    p_project_build.add_argument("--clean", action="store_true", help="remove build dir and rebuild kernels from source")
    p_project_build.add_argument("--json", action="store_true", help="emit machine-readable JSON build manifest/error")
    p_project_build.set_defaults(func=cmd_project_build)

    p_project_run = project_sub.add_parser(
        "run", help="build then run the Host entry or pure Core-1 kernel inside the Batch sandbox"
    )
    p_project_run.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_project_run.add_argument("--kernel", default=None, help="pure Core-1 project: kernel name to execute")
    p_project_run.add_argument("--network", choices=("deny", "allow"), default=None)
    p_project_run.add_argument("--workspace", choices=("ro", "rw"), default=None)
    p_project_run.add_argument("--wall-ms", type=int, default=None)
    p_project_run.add_argument("--cpu-ms", type=int, default=None)
    p_project_run.add_argument("--mem-mb", type=int, default=None)
    p_project_run.add_argument("--long-running", action="store_true")
    _add_capability_args(p_project_run)
    p_project_run.add_argument("args", nargs="*", help="arguments forwarded to the Host entry (use -- before them)")
    p_project_run.set_defaults(func=cmd_project_run)

    p_project_test = project_sub.add_parser(
        "test", help="build kernels then run project tests inside the Batch sandbox"
    )
    p_project_test.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_project_test.add_argument("--network", choices=("deny", "allow"), default=None)
    p_project_test.add_argument("--workspace", choices=("ro", "rw"), default=None)
    p_project_test.add_argument("--wall-ms", type=int, default=None)
    p_project_test.add_argument("--cpu-ms", type=int, default=None)
    p_project_test.add_argument("--mem-mb", type=int, default=None)
    p_project_test.add_argument("--long-running", action="store_true")
    _add_capability_args(p_project_test)
    p_project_test.set_defaults(func=cmd_project_test)

    p_service = sub.add_parser(
        "service",
        help="manage long-running Host services (start/status/stop/restart/logs/health)",
    )
    service_sub = p_service.add_subparsers(dest="service_command", required=True)

    p_service_start = service_sub.add_parser(
        "start", help="start a Host project as a managed background service"
    )
    p_service_start.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_service_start.add_argument("--name", default=None, help="service name (default: project name)")
    p_service_start.add_argument("--port", type=int, default=0, help="listen port (0 = auto allocate free port)")
    p_service_start.add_argument("--network", choices=("deny", "allow"), default="deny")
    p_service_start.add_argument("--workspace", choices=("ro", "rw"), default="ro")
    health_group = p_service_start.add_mutually_exclusive_group()
    health_group.add_argument("--health-url", default=None, help="HTTP health URL; {port} placeholder supported")
    health_group.add_argument("--health-tcp", default=None, help="TCP health address host:port; {port} supported")
    health_group.add_argument("--health-command", default=None, help="health command string (shlex split, exit 0 = healthy)")
    p_service_start.add_argument("--health-interval-ms", type=int, default=300)
    p_service_start.add_argument("--start-timeout-ms", type=int, default=5000)
    p_service_start.add_argument("--graceful-timeout-ms", type=int, default=3000)
    p_service_start.add_argument("--restart-policy", choices=("never", "on-failure"), default="never")
    p_service_start.add_argument("--max-restarts", type=int, default=0)
    p_service_start.add_argument("--log-max-bytes", type=int, default=1_000_000)
    p_service_start.add_argument("--log-backups", type=int, default=2)
    p_service_start.add_argument("--wall-ms", type=int, default=None, help="stop service after wall time limit (optional)")
    p_service_start.add_argument("--mem-mb", type=int, default=None, help="stop service when RSS exceeds MiB limit (optional)")
    _add_capability_args(p_service_start)
    p_service_start.add_argument(
        "--dependency-source",
        action="append",
        choices=("local", "pypi", "git", "url"),
        default=None,
        help="capability: allowed dependency provenance (repeatable; default local; no auto-install)",
    )
    p_service_start.add_argument("--json", action="store_true")
    p_service_start.add_argument("service_args", nargs="*", help="arguments forwarded to the Host entry (use -- before them)")
    p_service_start.set_defaults(func=cmd_service_start)

    p_service_status = service_sub.add_parser("status", help="show recorded service state")
    p_service_status.add_argument("dir", nargs="?", default=".")
    p_service_status.add_argument("--name", default=None)
    p_service_status.add_argument("--json", action="store_true")
    p_service_status.set_defaults(func=cmd_service_status)

    p_service_stop = service_sub.add_parser("stop", help="gracefully stop a service (then force kill on timeout)")
    p_service_stop.add_argument("dir", nargs="?", default=".")
    p_service_stop.add_argument("--name", default=None)
    p_service_stop.add_argument("--timeout-ms", type=int, default=None)
    p_service_stop.add_argument("--json", action="store_true")
    p_service_stop.set_defaults(func=cmd_service_stop)

    p_service_restart = service_sub.add_parser("restart", help="stop then start using the recorded service spec")
    p_service_restart.add_argument("dir", nargs="?", default=".")
    p_service_restart.add_argument("--name", default=None)
    p_service_restart.add_argument("--json", action="store_true")
    p_service_restart.set_defaults(func=cmd_service_restart)

    p_service_logs = service_sub.add_parser("logs", help="show captured service logs (bounded tail)")
    p_service_logs.add_argument("dir", nargs="?", default=".")
    p_service_logs.add_argument("--name", default=None)
    p_service_logs.add_argument("--lines", type=int, default=100)
    p_service_logs.add_argument("--json", action="store_true")
    p_service_logs.set_defaults(func=cmd_service_logs)

    p_service_health = service_sub.add_parser("health", help="run the configured live health check")
    p_service_health.add_argument("dir", nargs="?", default=".")
    p_service_health.add_argument("--name", default=None)
    p_service_health.add_argument("--timeout-ms", type=int, default=1000)
    p_service_health.add_argument("--json", action="store_true")
    p_service_health.set_defaults(func=cmd_service_health)

    p_internal = sub.add_parser(
        "internal", help="AI / acceptance pipeline (manifest, evidence, agent)"
    )
    internal_sub = p_internal.add_subparsers(dest="internal_command", required=True)
    _add_manifest_parser(internal_sub)
    _add_evidence_parser(internal_sub)
    _add_agent_parser(internal_sub)

    return parser


def _rewrite_legacy_alias(argv: list[str]) -> list[str]:
    """`keel evidence ...` -> `keel internal evidence ...` (hidden compatibility)."""
    if argv and argv[0] in INTERNAL_COMMANDS:
        return ["internal", argv[0], *argv[1:]]
    return argv


def main(argv: list[str] | None = None) -> int:
    raw = _rewrite_legacy_alias(list(sys.argv[1:] if argv is None else argv))
    # Split "--" ourselves: Python <=3.12.3 argparse loses the separator when
    # subcommand options (e.g. --network allow) precede it.
    forwarded: list[str] | None = None
    if "--" in raw:
        sep = raw.index("--")
        raw, forwarded = raw[:sep], raw[sep + 1 :]
    parser = build_parser()
    args = parser.parse_args(raw)
    if forwarded is not None:
        if args.func is cmd_project_run:
            args.args = list(forwarded)
        elif args.func is cmd_service_start:
            args.service_args = list(forwarded)
        else:
            parser.error("unrecognized arguments: -- " + " ".join(forwarded))
    return args.func(args)
