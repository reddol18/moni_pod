"""Entry point used by the plugin commands: `moni-pod <subcommand>`."""

from __future__ import annotations

import argparse
import json
import os
import sys

from . import config, guard, settings, status
from . import sync as sync_mod
from . import extend as extend_mod
from . import lock, notify
from . import start as start_mod
from . import stop as stop_mod
from .ledger import Ledger, utcnow
from .runpod_api import RunPodClient, RunPodError


SESSION_ENV = "CLAUDE_CODE_SESSION_ID"


def current_session(explicit: str | None) -> str | None:
    """Issue 14: "this session" must not depend on whether `--session` was typed. The commands pass
    `${CLAUDE_SESSION_ID}`; an agent running `moni-pod status --json` by hand usually does not. Claude Code sets
    CLAUDE_CODE_SESSION_ID in Bash/PowerShell tool and hook subprocesses to the same id as the hook JSON's
    `session_id` (https://code.claude.com/docs/en/env-vars), so it is the fallback. An explicit value wins."""
    return explicit or os.environ.get(SESSION_ENV) or None


def cmd_status(args: argparse.Namespace) -> int:
    now = utcnow()
    ledger_pods = Ledger().load()
    live = None
    errors: list[str] = []
    billed_today = None
    account = None

    if not args.offline:
        key = config.load_api_key()
        if not key:
            errors.append(config.key_not_found_message() + " - showing ledger only")
        else:
            client = RunPodClient(key)
            try:
                live = client.list_pods()
            except (RunPodError, OSError) as e:
                errors.append(f"could not list pods: {e} - showing ledger only")
            if live is not None:
                live = status.fill_ssh(live, lambda pid: client.get_pod(pid))  # issue 3: the list omits ssh.direct
            if live is not None and not args.no_sync:
                changes = sync_mod.plan(ledger_pods, live, now, client.pod_system_log)
                if changes:
                    sync_mod.apply(Ledger(), changes)
                    ledger_pods = Ledger().load()
                    errors += [f"ledger synced: {c.pod_id} {c.action} at {c.at} ({c.source})" for c in changes]
            if live is not None:
                try:
                    account = client.account()
                except (RunPodError, OSError, ValueError) as e:
                    errors.append(f"could not read account balance: {e}")
            if args.billing and live is not None:
                try:
                    from .cost import billed_total
                    billed_today = billed_total(client.pod_billing(bucket_size="day", last_n=1))
                except (RunPodError, OSError) as e:
                    errors.append(f"could not read billing: {e}")

    session_id = current_session(args.session)
    st = settings.load()
    rep = status.build(now, ledger_pods, live, session_id=session_id,
                       stale_stopped_hours=st.stale_stopped_hours)
    rep.session_id = session_id
    rep.errors = errors
    rep.billed_today_usd = billed_today
    rep.account = account
    modal_runs = Ledger().load_modal()  # issue 21 A: Modal runs next to the pods, ledger only
    rep.modal = status.modal_rows(now, modal_runs, session_id)
    if session_id:
        rep.session_budget_usd = st.session_budget_usd
        rep.session_committed_usd = round(start_mod.session_committed(ledger_pods, session_id, now, modal_runs), 4)
    if args.json:
        print(json.dumps(rep.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(status.render_text(rep))
    return 0


def _client() -> RunPodClient:
    key = config.load_api_key()
    if not key:
        raise SystemExit(config.key_not_found_message())
    return RunPodClient(key)


def _spec(args: argparse.Namespace) -> start_mod.Spec:
    return start_mod.Spec(
        gpu=args.gpu, gpu_count=args.count, cpu=args.cpu, vcpu=args.vcpu, cloud=args.cloud.upper(),
        template=args.template, image=args.image, hours=args.hours, budget_usd=args.budget,
        disk_gb=args.disk, volume_gb=args.volume, name=args.name,
        ttl_methods=args.ttl_methods.split(",") if args.ttl_methods else None,
        ssh_pubkey=None if args.no_local_ssh_key else (start_mod.find_local_pubkey() or (None, None))[1],
        model=_models_arg(args.model),
        model_include=[p.strip() for p in args.include.split(",") if p.strip()] if args.include else None,
        hf_secret=args.hf_secret)


def _models_arg(value):
    """`--model` is repeatable and takes comma lists (issue 12); one repo stays a plain string (0.2.0 shape)."""
    from . import prefetch
    repos = prefetch.split_models(value)
    if not repos:
        return None
    return repos[0] if len(repos) == 1 else repos


def _render_prefetch(pf: dict) -> list[str]:
    tag = "M" if pf.get("speed_tag") == "measured" else "A"
    inc = ",".join(pf.get("include") or []) or "all files"
    be = pf.get("break_even_sessions_per_month")
    if pf.get("models"):  # issue 12: one line per model, then the total
        head = [f"Models:     {len(pf['models'])}, downloaded one after another in the background at start "
                f"(include for each: {inc})"]
        for m in pf["models"]:
            head.append(f"  - {m['model']} -> {m['dir']}: {m['files']} files, {m['selected_gb']:g} GB of "
                        f"{m['repo_gb']:g} GB, ~{m['download_sec_est'] / 60:.1f} min"
                        + (" (gated)" if m.get("gated") else ""))
        head.append(f"Total:      {pf['files']} files, {pf['selected_gb']:g} GB of {pf['repo_gb']:g} GB in the repos")
    else:
        head = [f"Model:      {pf['model']} -> {pf['dir']} (downloads in the background at start; include: {inc})",
                f"            {pf['files']} files, {pf['selected_gb']:g} GB of {pf['repo_gb']:g} GB in the repo"]
    return head + [
        f"Download:   ~{pf['download_sec_est'] / 60:.1f} min at {pf['speed_gb_per_sec']:g} GB/s ({tag}), "
        f"billed ~${pf['download_usd_est']:.3f} at this pod's rate, every session",
        f"vs volume:  a network volume holding it costs ${pf['network_volume_month_usd']:.2f}/month (A, even with no "
        f"pod); re-downloading is cheaper below {be if be is not None else '?'} sessions/month",
    ]


def _render_quote(q: start_mod.Quote) -> str:
    hw = f"{q.hw_id} x{q.hw_count}" if q.compute == "GPU" else f"CPU {q.hw_id} {q.hw_count} vCPU"
    lines = [
        f"Pod:        {hw}, {q.cloud} cloud",
        f"Image:      {q.image}" + (f"  (template {q.template})" if q.template else ""),
        f"Disk:       container {q.disk_gb} GB, volume {q.volume_gb} GB",
        f"Max time:   {q.ttl_sec / 3600:g} h, then the pod stops itself (TTL)",
        f"Rate:       ${q.compute_per_hr:.4f}/h compute + ${q.running_disk_per_hr:.4f}/h disk",
        f"Max cost:   ${q.max_cost_usd:.2f} for this run",
        f"Budget:     ${q.budget_usd:.2f} per session (already committed: ${q.session_committed_usd:.2f})",
        f"If stopped: disk keeps costing ${q.stopped_disk_per_hr * 24:.4f}/day until deleted",
        f"Command:    {' '.join(q.argv) or '(none - keep alive)'} (wrapped with the TTL watchdog)",
    ]
    if q.ssh_key_source:
        lines.append(f"SSH:        your {q.ssh_key_source} is put on the pod (needed for /moni-pod:gpu-extend)")
    if q.prefetch:
        lines += _render_prefetch(q.prefetch)
    for w in q.warnings:
        lines.append(f"Note:       {w}")
    if q.problems:
        lines.append("REFUSED:")
        lines += [f"  - {p}" for p in q.problems]
    elif q.stock is None:
        lines.append("OK (price only - stock not checked). Needs the user's confirmation.")
    else:
        lines.append(f"OK to start (stock {q.stock}). Needs the user's confirmation.")
        if q.alternatives:
            lines.append("If it fails:  " + " | ".join(q.alternatives))
    return "\n".join(lines)


def cmd_quote(args: argparse.Namespace) -> int:
    client = _client()
    try:
        q = start_mod.quote(_spec(args), client=client, settings=settings.load(), session_id=args.session)
    except (start_mod.StartRefused, RunPodError) as e:
        print(f"REFUSED: {e}")
        return 2
    if args.json:
        print(json.dumps(q.to_dict(), indent=2))
    else:
        print(_render_quote(q))
        try:
            a = client.account()
            print(f"Account:    balance ${a.get('clientBalance', 0):.2f} - with Auto-Pay off this balance is the most "
                  f"you can lose. RunPod account spend limit ${a.get('spendLimit')}/h (info only; users cannot lower it)")
        except (RunPodError, OSError, ValueError):
            pass
    return 0 if q.ok else 2


def _render_resume(p: start_mod.ResumePlan) -> str:
    lines = [f"Resume:     {p.name} for up to {p.hours:g} h, then it stops itself (TTL)",
             f"Rate:       ${p.rate_per_hr:.4f}/h   Max cost: ${p.max_cost_usd:.2f}",
             f"Budget:     ${p.budget_usd:.2f} per session (already committed: ${p.session_committed_usd:.2f})"]
    lines += [f"Note:       {w}" for w in p.warnings]
    lines += (["REFUSED:"] + [f"  - {x}" for x in p.problems]) if p.problems else ["OK to resume (needs the user's confirmation)."]
    return "\n".join(lines)


def cmd_start(args: argparse.Namespace) -> int:
    client = _client()
    if args.resume:
        try:
            plan = start_mod.plan_resume(args.resume, hours=args.hours, session_id=args.session,
                                         settings=settings.load(), budget_usd=args.budget)
            if args.dry_run:
                print(_render_resume(plan))
                return 0 if plan.ok else 2
            pod = start_mod.execute_resume(plan, client=client, session_id=args.session)
        except (start_mod.StartRefused, guard.TokenError, RunPodError) as e:
            print(f"NOT RESUMED: {e}")
            return 2
        print(f"RESUMED {plan.name} status={pod.get('status', '?')}; stops itself after {plan.hours:g} h.")
        return 0
    if args.dry_run:
        return cmd_quote(args)
    try:
        q = start_mod.quote(_spec(args), client=client, settings=settings.load(), session_id=args.session)
        res = start_mod.execute(q, client=client, session_id=args.session)
    except start_mod.CreateFailed as e:
        print(f"NOT STARTED: RunPod refused the create: {e}. Nothing was created or billed.")
        alt = start_mod.secure_alternative(e.quote, client=client, settings=settings.load(), session_id=args.session)
        if alt is not None:
            print("Same spec on SECURE cloud (not started - the user must choose it with /moni-pod:gpu-start, "
                  "it can cost much more):")
            print(_render_quote(alt))
        elif e.quote.alternatives:
            print("In stock instead: " + " | ".join(e.quote.alternatives))
        return 2
    except (start_mod.StartRefused, guard.TokenError, RunPodError) as e:
        print(f"NOT STARTED: {e}")
        return 2
    print(f"STARTED {res.name} ({res.pod_id}) status={res.status} ${res.cost_per_hr:.4f}/h compute; "
          f"auto-stop at {res.deadline} (UTC). Max cost ${q.max_cost_usd:.2f}.")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    """Read-only catalog: so an agent never needs the API key to look up GPUs (task 0002)."""
    from . import catalog
    backend = getattr(args, "backend", "runpod")
    st = settings.load()
    credit = st.modal_monthly_credit_usd
    if backend == "modal":  # static table: no key, no network (ADR-0012 stage 0)
        if args.json:
            print(json.dumps({"backend": "modal", "static": True, "monthly_credit_usd": credit,
                              "gpus": catalog.modal_rows(args.min_vram, credit)}, indent=2))
        else:
            print(catalog.render_modal_list(args.min_vram, st.session_budget_usd, credit))
        return 0
    client = _client()
    offers, checked = catalog.gpu_offers(client, args.count)
    balance = None
    try:
        balance = client.account().get("clientBalance")
    except (RunPodError, OSError, ValueError):
        pass
    if args.json:
        out = {"stock_checked": checked, "balance": balance, "gpus": [o.__dict__ for o in offers]}
        if backend == "all":
            out["modal"] = {"static": True, "monthly_credit_usd": credit,
                            "gpus": catalog.modal_rows(args.min_vram, credit)}
        print(json.dumps(out, indent=2))
        return 0
    print(catalog.render_list(offers, checked, count=args.count, min_vram=args.min_vram, show_all=args.all,
                              balance=balance))
    if backend == "all":
        print("\n" + catalog.render_modal_list(args.min_vram, st.session_budget_usd, credit))
    return 0


def cmd_estimate(args: argparse.Namespace, client=None) -> int:
    """Read-only (issue 7): cost per result and wait time per in-stock GPU for one workload."""
    from . import assumptions, catalog, estimate, timings
    ws = assumptions.load_workloads()
    if not args.workload:
        if args.json:
            print(json.dumps({"workloads": sorted(ws)}, indent=2))
        else:
            print(estimate.render_workloads(ws))
        return 0
    if args.workload not in ws:
        print(f"unknown workload {args.workload!r}\n" + estimate.render_workloads(ws))
        return 2
    backend = getattr(args, "backend", "runpod")
    offers, checked, dc = [], True, None
    sd_fig, timeout_sec = None, None
    script = getattr(args, "script", None)
    if script:  # issue 22: Modal rows use the script's own scaledown_window; text scan, never imported
        from . import modal_script
        sfile = script.split("::", 1)[0]
        if not os.path.isfile(sfile):
            print(f"ESTIMATE FAILED: --script {sfile}: not a file")
            return 2
        conf = modal_script.read_settings(sfile)
        sd_fig, timeout_sec = conf.scaledown.figure(), conf.timeout.value
        if backend == "runpod":
            print("Note: --script only changes Modal rows (use --backend modal|all).")
    try:
        if backend != "modal":  # Modal only: static table, no RunPod key or network needed
            client = client or _client()
            offers, checked = catalog.gpu_offers(client, 1)
            dc = estimate.datacenter_stock(client, args.datacenter) if args.datacenter else None
        e = estimate.build(ws[args.workload], offers, checked, count=args.count, items=timings.Timings().load(),
                           max_wait=args.max_wait, budget=args.budget,
                           cloud=args.cloud.upper() if args.cloud else None, mode=args.mode,
                           sessions_per_month=args.sessions_per_month, dc_stock=dc, datacenter=args.datacenter,
                           backend=backend, session_budget=settings.load().session_budget_usd,
                           modal_scaledown=sd_fig, modal_timeout_sec=timeout_sec)
    except (estimate.EstimateError, RunPodError) as err:
        print(f"ESTIMATE FAILED: {err}")
        return 2
    print(json.dumps(e.to_dict(), indent=2) if args.json else estimate.render(e))
    return 0


def cmd_advise(args: argparse.Namespace, client=None, usable=None) -> int:
    """Read-only (issue 21 B): RunPod or Modal for a usage plan. Usability by existence checks only."""
    from . import advise, assumptions, catalog, estimate, timings
    ws = assumptions.load_workloads()
    if args.workload not in ws:
        print(f"unknown workload {args.workload!r}\n" + estimate.render_workloads(ws))
        return 2
    u = usable or advise.detect()
    sd_fig, timeout_sec = None, None
    if args.script:
        from . import modal_script
        sfile = args.script.split("::", 1)[0]
        if not os.path.isfile(sfile):
            print(f"ADVISE FAILED: --script {sfile}: not a file")
            return 2
        conf = modal_script.read_settings(sfile)
        sd_fig, timeout_sec = conf.scaledown.figure(), conf.timeout.value
    offers, checked, rp_err = [], True, None
    if u.runpod:
        try:
            offers, checked = catalog.gpu_offers(client or _client(), 1)
        except (RunPodError, OSError) as e:
            rp_err = f"could not read RunPod prices and stock: {e}"
    st = settings.load()
    try:
        a = advise.build(ws[args.workload], count=args.count, usable=u, offers=offers, stock_checked=checked,
                         items=timings.Timings().load(), runs_per_month=args.runs_per_month,
                         deadline_min=args.deadline_min, model_cached=args.model_cached, modal_scaledown=sd_fig,
                         modal_timeout_sec=timeout_sec, script=args.script, idle_min=args.idle_min,
                         session_budget=st.session_budget_usd, modal_credit=st.modal_monthly_credit_usd,
                         runpod_error=rp_err)
    except estimate.EstimateError as err:
        print(f"ADVISE FAILED: {err}")
        return 2
    print(json.dumps(a.to_dict(), indent=2) if args.json else advise.render(a))
    return 0


def _unknown_workloads(ids: set[str], strict: bool, verb: str) -> bool:
    """Warn (or with --strict refuse) when a timing names a workload id that `estimate` does not know: a typo would
    otherwise be stored under an id no estimate ever reads. Returns True when the caller must refuse."""
    import difflib
    from . import assumptions
    known = assumptions.load_workloads()
    unknown = sorted(i for i in ids if i and i not in known)
    for wid in unknown:
        close = difflib.get_close_matches(wid, list(known), n=3, cutoff=0.5)
        print(f"{'NOT ' + verb if strict else 'WARNING'}: workload {wid!r} is not a known workload (built-in or "
              f"~/.moni_pod/workloads.json)" + (f"; closest: {', '.join(close)}" if close else "")
              + ("" if strict else ". Recorded anyway; `estimate` reads it only under this exact id."))
    return bool(unknown) and strict


def cmd_timing(args: argparse.Namespace) -> int:
    """Record or list measured timings (issue 7 'learn from real runs', issue 10 cold vs warm). Numbers only."""
    from . import timings
    store = timings.Timings()
    if args.timing_cmd == "list":
        items = store.load()
        if args.json:
            from dataclasses import asdict
            print(json.dumps([asdict(t) for t in items], indent=2))
            return 0
        if not items:
            print("No timings recorded yet. Add one with `moni-pod timing add`.")
        for t in items:
            what = t.workload or t.model or "-"
            extra = (f" {t.gb:g} GB" if t.gb else "") + (f" {t.mb:g} MB" if t.mb else "") + \
                    (f" x{t.results}" if t.results > 1 else "") + \
                    (" warm" if t.warm else (" cold" if t.phase == "generate" else ""))
            print(f"{t.at} {t.phase:8s} {t.seconds:9.1f}s {t.gpu[:28]:28s} {what}{extra}"
                  + (f"  ({t.note})" if t.note else ""))
        return 0
    gpu = args.gpu
    if not gpu and args.pod:
        rec = Ledger().get(args.pod)
        gpu = rec.hw_id if rec else None
    if args.timing_cmd == "import":
        return _timing_import(args, store, gpu)
    if not gpu:
        print("NOT RECORDED: give --gpu <GPU type id> or --pod <moni_pod pod id>")
        return 2
    try:
        t = timings.Timing(phase=args.phase, seconds=args.seconds, gpu=gpu, workload=args.workload, model=args.model,
                           results=args.results, warm=args.warm, gb=args.gb, mb=args.mb, pod_id=args.pod,
                           note=args.note or "")
    except ValueError as e:
        print(f"NOT RECORDED: {e}")
        return 2
    if _unknown_workloads({t.workload} if t.workload else set(), args.strict, "RECORDED"):
        return 2
    store.add(t)
    print(f"RECORDED {t.phase} {t.seconds:g} s on {t.gpu}" + (f" for {t.workload}" if t.workload else ""))
    return 0


def _timing_import(args: argparse.Namespace, store, gpu: str | None) -> int:
    """JSON Lines of Timing fields (issue 9/10 dogfood). All or nothing; numbers and ids only."""
    from collections import Counter
    from . import timings
    if args.pod and not gpu:
        print(f"NOT IMPORTED: {args.pod} is not in the moni_pod ledger; give --gpu instead")
        return 2
    try:
        with open(args.file, encoding="utf-8-sig") as f:
            text = f.read()
    except OSError as e:
        print(f"NOT IMPORTED: cannot read {args.file}: {e}")
        return 2
    items, errors = timings.parse_import(text, gpu=gpu, workload=args.workload, pod_id=args.pod)
    if errors:
        print(f"NOT IMPORTED: {len(errors)} line(s) refused, nothing recorded ({len(items)} line(s) were valid). "
              "Fix the file and import it again.")
        for e in errors[:20]:
            print("  " + e)
        if len(errors) > 20:
            print(f"  ... {len(errors) - 20} more")
        return 2
    if not items:
        print("NOT IMPORTED: no timing lines in the file")
        return 2
    if _unknown_workloads({t.workload for t in items if t.workload}, args.strict, "IMPORTED"):
        print("NOT IMPORTED: nothing recorded (--strict). Fix the workload id(s) and import again.")
        return 2
    store.add_many(items)
    c = Counter((t.phase, t.warm if t.phase == "generate" else None) for t in items)
    parts = []
    for (phase, warm), k in sorted(c.items(), key=lambda x: (x[0][0], str(x[0][1]))):
        parts.append(f"{k} {phase}" + ("" if warm is None else (" warm" if warm else " cold")))
    print(f"IMPORTED {len(items)} timing(s): " + ", ".join(parts)
          + f". GPU(s): {', '.join(sorted({t.gpu for t in items}))}."
          + (f" Workload(s): {', '.join(sorted({t.workload for t in items if t.workload}))}." if any(
              t.workload for t in items) else "")
          + " `moni-pod estimate` now uses them as measured (M).")
    return 0


def cmd_prefetch_status(args: argparse.Namespace, client=None, ssh=None) -> int:
    """Read-only on RunPod (issue 8): read the pod's prefetch status over SSH and record it."""
    from . import prefetch
    try:
        pf = prefetch.check(args.pod, client=client or _client(), ssh=ssh)
    except (prefetch.PrefetchStatusError, RunPodError, OSError) as e:
        print(f"PREFETCH STATUS UNKNOWN: {e}")
        return 2
    print(json.dumps(pf, indent=2) if args.json else prefetch.summary_line(pf))
    return 0


def cmd_secrets(args: argparse.Namespace, client=None) -> int:
    """Read-only (issue 11): the account's RunPod secret NAMES, so an agent can check `--hf-secret` without the API
    key or the RunPod MCP. Values are write-only in RunPod and dropped by the client before this sees anything."""
    try:
        names = (client or _client()).list_secret_names()
    except (RunPodError, OSError, ValueError) as e:
        print(f"SECRETS UNKNOWN: could not list RunPod secret names: {e}")
        return 2
    if args.json:
        print(json.dumps({"names": names}, indent=2))
        return 0
    if not names:
        print("No RunPod secrets in this account. Create one in the RunPod console -> Secrets "
              f"({start_mod.SECRETS_CONSOLE}); the value is typed there by the user, never given to the agent.")
        return 0
    print(f"RunPod secrets in this account (names only, values are never read): {len(names)}")
    for n in names:
        print(f"  - {n}")
    print("Use one with --hf-secret <name> on /moni-pod:gpu-start.")
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    retrieved = {"yes": True, "no": False, None: None}[args.retrieved]
    try:
        s = stop_mod.stop_pod(args.pod, action=args.action, session_id=args.session, client=_client(),
                              retrieved=retrieved, discard_unretrieved=args.discard_unretrieved)
    except (stop_mod.StopRefused, guard.TokenError, RunPodError) as e:
        print(f"NOT DONE: {e}")
        return 2
    print(("TERMINATED " if args.action == "terminate" else "STOPPED ") + stop_mod.render(s))
    return 0


def cmd_reconcile(args: argparse.Namespace, client=None, modal_report=None) -> int:
    """RunPod pods (needs the key) and Modal runs (issue 20: `modal billing report --json`, read-only)."""
    from . import modal_run
    rc = 0
    backend = getattr(args, "backend", "all")
    if backend in ("runpod", "all"):
        if client is None and not config.load_api_key():
            if backend == "runpod":
                raise SystemExit(config.key_not_found_message())
            print("RunPod: skipped (" + config.KEY_NAME + " not found)")
        else:
            for s in stop_mod.reconcile(client=client or _client()):
                print(stop_mod.render(s))
    if backend in ("modal", "all"):
        pending = [r for r in Ledger().load_modal() if not r.billed_final and r.status != "RUNNING"]
        if pending:
            try:
                kw = {"report": modal_report} if modal_report else {}
                for s in modal_run.reconcile(**kw):
                    print(modal_run.render_settlement(s))
            except (RuntimeError, ValueError) as e:
                print(f"Modal: could not read billing: {e}")
                rc = 2
        elif backend == "modal":
            print("Modal: no runs waiting for a billed figure.")
    return rc


def cmd_modal_run(args: argparse.Namespace, runner=None) -> int:
    """Issue 21 A: a Modal run the user approved with /moni-pod:modal-run (single-use token tied to this exact run by
    the --dry-run approval summary), checked against the shared session budget and recorded in the ledger."""
    from . import modal_run
    session = current_session(args.session)
    p = modal_run.plan(args.script, args.script_args, gpu=args.gpu, workload=args.workload, count=args.count,
                       minutes=args.minutes, budget=args.budget, session_id=session, settings=settings.load(),
                       inputs=args.inputs)
    if args.dry_run:
        tok, err = None, None
        try:
            tok = modal_run.bind_approval(p, session)
        except guard.TokenError as e:
            err = str(e)
        if args.json:
            print(json.dumps({**p.to_dict(), "approval": tok.id if tok else None, "approval_error": err}, indent=2))
        else:
            print(modal_run.render(p))
            if p.ok:
                if tok:
                    print(f"Approval: {tok.id} from /moni-pod:modal-run is now tied to exactly this run (script, its "
                          f"content, args, GPU, --input files), valid until {tok.expires} UTC. After the user confirms, run the same "
                          "command without --dry-run.")
                elif err:
                    print(f"NOT APPROVED: {err}")
                else:
                    print("No approval yet: the user types /moni-pod:modal-run (single use, 15 min).")
        return 0 if p.ok and not err else 2
    print(modal_run.render(p))
    if not p.ok:
        print("NOT RUN: refused (see above). Nothing was started.")
        return 2
    try:
        kw = {"runner": runner} if runner else {}
        run = modal_run.execute(p, session_id=session, **kw)
    except (modal_run.ModalRunRefused, guard.TokenError) as e:
        print(f"NOT RUN: {e} Nothing was started.")
        return 2
    print(f"MODAL RUN {run.status}: app {run.app_id or 'id not seen'}, exit {run.exit_code}, estimate "
          f"${run.est_usd:.3f}. The billed figure comes from `moni-pod reconcile` (a few minutes after the run; "
          "provisional at first).")
    if run.status == "DONE":
        return 0
    return 130 if run.status == "INTERRUPTED" else (run.exit_code or 1)


def cmd_extend(args: argparse.Namespace) -> int:
    try:
        r = extend_mod.extend(args.pod, args.hours, session_id=args.session, client=_client(), settings=settings.load())
    except (extend_mod.ExtendRefused, guard.TokenError, RunPodError) as e:
        print(f"NOT EXTENDED: {e}")
        return 2
    print(f"EXTENDED {r.pod_id}: auto-stop moved {r.old_deadline} -> {r.new_deadline} (UTC), "
          f"extra cost up to ${r.extra_max_usd:.2f}")
    return 0


def explain_spend(sub: str, argv: list[str], session_id: str) -> str:
    """Text for the PreToolUse `ask` prompt, computed by the hook from the command itself
    (not from anything Claude wrote)."""
    from .ledger import Ledger
    if sub == "start":
        a = build_parser().parse_args(["start", *argv])
        if a.resume:
            p = start_mod.plan_resume(a.resume, hours=a.hours, session_id=session_id, settings=settings.load(),
                                      budget_usd=a.budget)
            return (f"RESUME {p.name} for up to {p.hours:g} h (then it stops itself). "
                    f"Max cost ${p.max_cost_usd:.2f} at ${p.rate_per_hr:.3f}/h." + (" REFUSED: " + "; ".join(p.problems) if p.problems else ""))
        q = start_mod.quote(_spec(a), client=_client(), settings=settings.load(), session_id=session_id)
        hw = f"{q.hw_id} x{q.hw_count}" if q.compute == "GPU" else f"CPU {q.hw_id} {q.hw_count} vCPU"
        text = (f"START {hw} ({q.cloud}) for up to {q.ttl_sec / 3600:g} h, then it stops itself. "
                f"Max cost ${q.max_cost_usd:.2f} (${q.compute_per_hr + q.running_disk_per_hr:.3f}/h). "
                f"Session budget ${q.budget_usd:.2f}, already committed ${q.session_committed_usd:.2f}.")
        if q.volume_gb:
            text += f" Stopped, its {q.volume_gb} GB volume costs ${q.stopped_disk_per_hr * 24:.3f}/day until deleted."
        if q.prefetch:
            pf = q.prefetch
            text += (f" Downloads model {pf['model']} ({pf['selected_gb']:g} GB, ~{pf['download_sec_est'] / 60:.0f} min "
                     f"billed ~${pf['download_usd_est']:.2f}, estimate).")
        if q.problems:
            text += " REFUSED: " + "; ".join(q.problems)
        return text
    if sub == "stop":
        a = build_parser().parse_args(["stop", *argv])
        rec = Ledger().get(a.pod)
        name = rec.name if rec else a.pod
        kept = "results copied off: " + ({"yes": "yes", "no": "NO - they will be lost"}.get(a.retrieved, "not answered"))
        return f"DELETE pod {name} permanently ({kept}). Everything on it, including the volume, is gone."
    if sub == "extend":
        a = build_parser().parse_args(["extend", *argv])
        rec = Ledger().get(a.pod)
        rate = (rec.cost_per_hr + rec.running_disk_per_hr) if rec else 0.0
        return (f"EXTEND {rec.name if rec else a.pod} by {a.hours:g} h; extra cost up to ${a.hours * rate:.2f} "
                f"(${rate:.3f}/h).")
    if sub == "modal-run":
        from . import modal_run
        a = parse_args(["modal-run", *argv])
        p = modal_run.plan(a.script, a.script_args, gpu=a.gpu, workload=a.workload, count=a.count, minutes=a.minutes,
                           budget=a.budget, session_id=session_id, settings=settings.load(), inputs=a.inputs)
        tok = guard.find_valid("modal", session_id)
        match = ("matches the approved summary" if tok and tok.bound == p.fingerprint else
                 "does NOT match an approved summary - it will be refused")
        gpu = f"Modal {p.gpu}" + (f" x{p.gpu_count}" if p.gpu_count > 1 else "") if p.gpu else "unknown GPU"
        cost = (f"expected {'>=' if p.est_lower_bound else ''}{(p.est_sec or 0) / 60:.1f} min, "
                f"{'>=' if p.est_lower_bound else ''}${p.est_usd:.3f} ({p.est_tag})" if p.est_usd is not None
                else "cost unknown")
        text = (f"MODAL RUN `modal run {p.script}" + (" " + " ".join(modal_run.redact_args(p.args)) if p.args else "")
                + f"` on {gpu}, {cost}. Session budget ${p.budget_usd:.2f} (RunPod + Modal), already committed "
                f"${p.session_committed_usd:.2f}. Stops when the script ends; {match}.")
        if p.problems:
            text += " REFUSED: " + "; ".join(p.problems)
        return text
    return ""


def read_hook_stdin() -> str:
    """Claude Code sends UTF-8. Issue 2: `sys.stdin.read()` decodes with the locale (cp949 on Korean Windows),
    turning Korean args into lone surrogates. Read the bytes; `utf-8-sig` also drops a BOM (PowerShell 5.1 pipes)."""
    buf = getattr(sys.stdin, "buffer", None)
    if buf is None:  # already text (tests, embedded callers)
        return sys.stdin.read()
    return buf.read().decode("utf-8-sig", errors="replace")


def cmd_hook(args: argparse.Namespace) -> int:
    """Hook entry points. Read the event JSON on stdin, print the hook JSON output."""
    event = json.loads(read_hook_stdin() or "{}")
    trace = os.environ.get("MONI_POD_HOOK_TRACE")  # test aid: record which calls reached the hook
    if trace:
        with open(trace, "a", encoding="utf-8") as f:
            f.write(json.dumps({"event": args.event, "tool": event.get("tool_name"),
                                "input": str(event.get("tool_input"))[:200]}) + "\n")
    if args.event == "user-prompt-expansion":
        out = guard.handle_user_prompt_expansion(event)
    elif args.event == "session-start":
        out = notify.session_start(event)
    elif args.event == "session-end":
        notify.session_end(event)  # desktop notification + stderr; JSON would be discarded
        out = None
    else:
        out = lock.handle_pre_tool_use(event, explain=explain_spend)
    if out:
        print(json.dumps(out))  # ASCII-escaped: safe whatever the console code page
    return 0


def _add_spec_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--session", required=True, help="Claude Code session id")
    p.add_argument("--gpu", help="GPU type id, e.g. 'NVIDIA GeForce RTX 4090'")
    p.add_argument("--count", type=int, default=1, help="GPU count")
    p.add_argument("--cpu", help="CPU flavor id, e.g. cpu3c")
    p.add_argument("--vcpu", type=int, default=2)
    p.add_argument("--cloud", default="SECURE", help="SECURE or COMMUNITY")
    p.add_argument("--template", help="RunPod template id, e.g. runpod-torch-v280")
    p.add_argument("--image", help="docker image (overrides the template's)")
    p.add_argument("--hours", type=float, help="max run time (TTL); default from settings")
    p.add_argument("--budget", type=float, help="session budget USD; default from settings")
    p.add_argument("--disk", type=int, help="container disk GB")
    p.add_argument("--volume", type=int, help="persistent volume GB (GPU pods only)")
    p.add_argument("--name")
    p.add_argument("--ttl-methods", help=argparse.SUPPRESS)  # e.g. "curl": prove one stop path in tests
    p.add_argument("--no-local-ssh-key", action="store_true", help="do not put ~/.ssh/*.pub on the pod")
    p.add_argument("--model", action="append",
                   help="Hugging Face repo to download in the background at start (issue 8); repeat it (or give a "
                        "comma list) for several models, downloaded one after another (issue 12)")
    p.add_argument("--include", help="comma-separated file patterns to download, e.g. '*.safetensors,*.json'; "
                                     "applied to every --model")
    p.add_argument("--hf-secret", help="name of the RunPod secret holding the HF token (gated models); "
                                       "never the token itself")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="moni-pod")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("status", help="show pods, elapsed time, TTL left and estimated cost (read-only)")
    s.add_argument("--session", help="Claude Code session id, to mark this session's pods (default: "
                   f"${SESSION_ENV}, which Claude Code sets in its Bash/PowerShell tools)")
    s.add_argument("--json", action="store_true")
    s.add_argument("--billing", action="store_true", help="also read today's RunPod pod billing")
    s.add_argument("--offline", action="store_true", help="ledger only; do not call RunPod")
    s.add_argument("--no-sync", action="store_true", help="do not record stops/starts seen on RunPod in the ledger")
    s.set_defaults(func=cmd_status)

    q = sub.add_parser("quote", help="price a pod and check TTL cap and budget (read-only)")
    _add_spec_args(q)
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=cmd_quote)

    st = sub.add_parser("start", help="create the pod (needs a token from the user's /moni-pod:gpu-start)")
    _add_spec_args(st)
    st.add_argument("--resume", metavar="POD_ID", help="restart a stopped moni_pod pod for one more TTL run")
    st.add_argument("--dry-run", action="store_true", help="price only (same as quote)")
    st.set_defaults(func=cmd_start)

    sp = sub.add_parser("stop", help="stop (no token) or terminate (token + retrieval answer) a pod, then settle")
    sp.add_argument("--session", required=True)
    sp.add_argument("--pod", required=True)
    sp.add_argument("--action", choices=["stop", "terminate"], required=True)
    sp.add_argument("--retrieved", choices=["yes", "no"], help="user's answer: were the results copied off the pod?")
    sp.add_argument("--discard-unretrieved", action="store_true", help="user explicitly chose to delete unretrieved results")
    sp.set_defaults(func=cmd_stop)

    ex = sub.add_parser("extend", help="push a running pod's auto-stop over SSH (needs /moni-pod:gpu-extend token)")
    ex.add_argument("--session", required=True)
    ex.add_argument("--pod", required=True)
    ex.add_argument("--hours", type=float, required=True)
    ex.set_defaults(func=cmd_extend)

    ls = sub.add_parser("list", help="GPUs: VRAM, SECURE/COMMUNITY price and pod stock, hours the balance covers (read-only)")
    ls.add_argument("--count", type=int, default=1, help="GPUs per pod")
    ls.add_argument("--min-vram", type=int, default=0, help="only GPUs with at least this many GB")
    ls.add_argument("--all", action="store_true", help="include GPUs with no stock")
    ls.add_argument("--backend", choices=["runpod", "modal", "all"], default="runpod",
                    help="modal: static Modal price table (no account, no stock); all: both")
    ls.add_argument("--json", action="store_true")
    ls.set_defaults(func=cmd_list)

    es = sub.add_parser("estimate", help="cost per result and wait time per in-stock GPU for a workload (read-only)")
    es.add_argument("--workload", help="workload id; omit to list workloads")
    es.add_argument("--count", type=int, default=1, help="number of results wanted")
    es.add_argument("--max-wait", type=float, help="max seconds to wait per result once the pod is warm")
    es.add_argument("--budget", type=float, help="max total USD for the N results")
    es.add_argument("--cloud", choices=["SECURE", "COMMUNITY", "secure", "community"])
    es.add_argument("--mode", choices=["interactive", "batch"], default="batch")
    es.add_argument("--sessions-per-month", type=float, help="for re-download vs network volume")
    es.add_argument("--datacenter", help="only stock in this data center (where a network volume would live)")
    es.add_argument("--backend", choices=["runpod", "modal", "all"], default="runpod",
                    help="modal: static Modal prices, per-second billing; all: RunPod and Modal in one table")
    es.add_argument("--script", help="Modal app file: Modal rows use its scaledown_window and show its timeout as "
                                     "the cap per call (text scan; the file is never imported)")
    es.add_argument("--json", action="store_true")
    es.set_defaults(func=cmd_estimate)

    ad = sub.add_parser("advise", help="RunPod or Modal for a usage plan: recommended backend + GPU, $ and wall time "
                                       "on each side, break-even N (read-only)")
    ad.add_argument("--workload", required=True, help="workload id (see `moni-pod estimate`)")
    ad.add_argument("--count", type=int, default=1, help="results per run")
    ad.add_argument("--runs-per-month", type=float, help="also compare the monthly cost, storage included")
    ad.add_argument("--deadline-min", type=float, help="drop options whose wall time for one run exceeds this")
    ad.add_argument("--script", help="Modal app file: its scaledown_window and timeout (text scan, never imported)")
    ad.add_argument("--model-cached", choices=["none", "runpod", "modal", "both"], default="none",
                    help="model already stored: runpod = network volume, modal = Modal Volume (default none)")
    ad.add_argument("--idle-min", type=float, help="RunPod: minutes the pod stays up after the work until it is "
                                                  "stopped (default 5, assumed)")
    ad.add_argument("--json", action="store_true")
    ad.set_defaults(func=cmd_advise)

    tm = sub.add_parser("timing", help="record or list measured timings used by estimate (numbers only)")
    tsub = tm.add_subparsers(dest="timing_cmd", required=True)
    ta = tsub.add_parser("add", help="record one measurement")
    ta.add_argument("--phase", choices=["download", "startup", "generate", "retrieve"], required=True)
    ta.add_argument("--seconds", type=float, required=True)
    ta.add_argument("--gpu", help="GPU type id (or give --pod)")
    ta.add_argument("--pod", help="moni_pod pod id the run was on (fills --gpu)")
    ta.add_argument("--workload", help="workload id (startup/generate)")
    ta.add_argument("--model", help="Hugging Face repo (download)")
    ta.add_argument("--results", type=int, default=1,
                    help="results produced (generate) or copied off (retrieve) in --seconds")
    ta.add_argument("--warm", action="store_true", help="pod already up and model loaded")
    ta.add_argument("--gb", type=float, help="download size in GB")
    ta.add_argument("--mb", type=float, help="retrieve: size copied off the pod in MB")
    ta.add_argument("--note", help="short free text, e.g. '1024px 28 steps' - never a prompt")
    ta.add_argument("--strict", action="store_true", help="refuse an unknown workload id instead of warning")
    ti = tsub.add_parser("import", help="record many measurements from a JSON Lines file (all or nothing)")
    ti.add_argument("file", help="one JSON object per line with Timing fields: phase, seconds, results, warm, "
                                 "workload, gpu, gb, mb, model, note - nothing else")
    ti.add_argument("--pod", help="moni_pod pod id the runs were on (fills gpu from the ledger)")
    ti.add_argument("--gpu", help="GPU type id for lines without one")
    ti.add_argument("--workload", help="workload id for lines without one")
    ti.add_argument("--strict", action="store_true", help="refuse the file if a workload id is unknown")
    tl = tsub.add_parser("list", help="show recorded timings")
    tl.add_argument("--json", action="store_true")
    tm.set_defaults(func=cmd_timing)

    pfs = sub.add_parser("prefetch-status", help="model prefetch progress on a pod, over SSH (read-only)")
    pfs.add_argument("--pod", required=True)
    pfs.add_argument("--json", action="store_true")
    pfs.set_defaults(func=cmd_prefetch_status)

    sc = sub.add_parser("secrets", help="names of the account's RunPod secrets, for --hf-secret (read-only; "
                                        "values are never read)")
    sc.add_argument("--json", action="store_true")
    sc.set_defaults(func=cmd_secrets)

    sl = sub.add_parser("statusline", help="one line for the Claude Code status line (ledger only)")
    sl.set_defaults(func=lambda a: (print(notify.statusline()), 0)[1])

    rc = sub.add_parser("reconcile", help="re-read RunPod billing for unsettled pods (close terminated ones) and "
                                          "Modal billing for Modal runs (read-only)")
    rc.add_argument("--backend", choices=["runpod", "modal", "all"], default="all")
    rc.set_defaults(func=cmd_reconcile)

    mr = sub.add_parser("modal-run", help="run `modal run <script>` approved by the user's /moni-pod:modal-run "
                                          "(budget check, ledger); `--dry-run` = approval summary only",
                        usage="moni-pod modal-run SCRIPT[::function] [options] [-- script args]")
    mr.add_argument("script", help="Modal app file, optionally ::function (as for `modal run`)")
    mr.add_argument("--session", help=f"Claude Code session id (default: ${SESSION_ENV})")
    mr.add_argument("--gpu", help="Modal GPU, e.g. L40S, A100-80GB, H100:2 (default: the gpu=\"...\" in the script)")
    mr.add_argument("--workload", help="workload id for the estimate (see `moni-pod estimate`)")
    mr.add_argument("--count", type=int, default=1, help="results the run makes (with --workload)")
    mr.add_argument("--minutes", type=float, help="expected run time in minutes (instead of / on top of --workload)")
    mr.add_argument("--budget", type=float, help="session budget USD; default from settings")
    mr.add_argument("--input", dest="inputs", action="append", default=[], metavar="PATH",
                    help="local file the script reads (repeatable): its sha256 is in the approval, so a change after "
                         "--dry-run voids it; the summary shows name and size only")
    mr.add_argument("--dry-run", action="store_true", help="approval summary only; ties a pending approval to it")
    mr.add_argument("--json", action="store_true", help="with --dry-run")
    mr.set_defaults(func=cmd_modal_run, script_args=[])

    h = sub.add_parser("hook", help="Claude Code hook entry point (reads event JSON on stdin)")
    h.add_argument("event", choices=["user-prompt-expansion", "pre-tool-use", "session-start", "session-end"])
    h.set_defaults(func=cmd_hook)
    return p


def parse_args(argv: list[str]) -> argparse.Namespace:
    """`modal-run SCRIPT [options] -- a b c`: everything after the first `--` goes to the script unparsed."""
    argv = list(argv)
    extra: list[str] = []
    if argv and argv[0] == "modal-run" and "--" in argv:
        i = argv.index("--")
        argv, extra = argv[:i], argv[i + 1:]
    args = build_parser().parse_args(argv)
    if args.command == "modal-run":
        args.script_args = extra
    return args


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = parse_args(sys.argv[1:] if argv is None else argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
