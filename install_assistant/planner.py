"""build_install_plan logic: ask only decision questions that change the outcome, then freeze a plan."""
import subprocess

from . import winget
from .catalog import (VS_ALL_IDS, VS_EDITION_NOTES, VS_IDS, VS_WORKLOADS, is_visual_studio, resolve_profile,
                      vs_hints)
from .jobs import PlanStore
from .models import Option, PackageInfo, PlanIn, PlanOut, Question
from .results import ToolError


def _preview(argv: list[str]) -> str:
    return subprocess.list2cmdline(["winget", *argv[1:]])  # display only; never executed as a string


def _vs_questions(year: str, edition: str | None, workloads: list[str] | None) -> list[Question]:
    questions: list[Question] = []
    if edition is None:
        editions = [e for (y, e) in VS_IDS if y == year]
        questions.append(Question(
            param="edition", type="single_select", question=f"Which Visual Studio {year} edition?",
            options=[Option(value=e, label=e.capitalize(), note=VS_EDITION_NOTES[e]) for e in editions],
            default="community"))
    if workloads is None:
        questions.append(Question(
            param="workloads", type="multi_select",
            question="Which workloads to install? (each adds several GB). Pass [] for the bare IDE only.",
            options=[Option(value=k.rsplit(".", 1)[1], label=v) for k, v in VS_WORKLOADS.items()],
            hint="C#/.NET desktop -> ManagedDesktop; web -> NetWeb; C++ -> NativeDesktop; Python -> Python."))
    return questions


def _needs_decision(questions: list[Question], next_step: str) -> PlanOut:
    return PlanOut(status="needs_user_decision", questions=questions, next_step=next_step)


async def build_plan(a: PlanIn, store: PlanStore) -> PlanOut:
    winget.require_winget()
    warnings: list[str] = []
    override: str | None = None
    components: list[str] = []
    est = "1-10 minutes"

    if is_visual_studio(a.app) or (a.package_id in VS_ALL_IDS):
        year_hint, edition_hint = vs_hints(a.app)
        year = a.vs_release or year_hint or "2026"
        edition = a.edition or edition_hint
        pkg_id = a.package_id
        if pkg_id is None and edition and (year, edition) not in VS_IDS:
            raise ToolError("INVALID_COMBINATION", f"Visual Studio {year} has no '{edition}' package id here.",
                            "Use vs_release='2022' for buildtools, or pick community/professional/enterprise.")
        questions = _vs_questions(year, edition if pkg_id is None else "given", a.workloads)
        if questions:
            return _needs_decision(
                questions, "Ask the user these questions in ONE message, then call build_install_plan again "
                           "with the same app plus the answers as the named parameters.")
        pkg_id = pkg_id or VS_IDS[(year, edition or "community")]
        source, name, est = "winget", f"Visual Studio {year} {edition or ''}".strip().title(), "20-60+ minutes"
        components = a.workloads or []
        parts = ["--passive", "--norestart", "--wait"]
        for w in components:
            parts += ["--add", w]
        override = " ".join(parts)
        warnings += [
            "Needs administrator approval: Windows will show a UAC prompt on the user's screen.",
            "Large download (several GB, up to 30+ GB with many workloads). The installer window may appear - do not close it.",
            "A restart may be required afterwards.",
        ]
        existing = await winget.vswhere()
        if existing:
            names = ", ".join(f"{e['name']} {e['version']}" for e in existing[:3])
            warnings.append(f"Visual Studio is already installed ({names}). winget will not add workloads to an "
                            "existing install - use the Visual Studio Installer's 'Modify' instead.")
    else:
        profile = resolve_profile(a.app) if a.package_id is None else None
        if a.package_id:
            pkg_id, source, name = a.package_id, a.source or "winget", a.package_id
        elif profile:
            c = profile.candidates[0]
            pkg_id, source, name, est = c.id, c.source, profile.display, profile.est_duration
            warnings += list(profile.notes)
        else:
            found, _ = await winget.search_sources(a.app, a.source or "winget", 5)
            if not found:
                raise ToolError("NO_MATCH", f"No winget package matches '{a.app}'.",
                                "Try another name, or use check_app_status to browse search results.")
            exact = [f for f in found if f["name"].lower() == a.app.lower()]
            pick = exact[0] if len(exact) == 1 else (found[0] if len(found) == 1 else None)
            if pick is None:
                return _needs_decision([Question(
                    param="package_id", type="single_select", question=f"Several packages match '{a.app}'. Which one?",
                    options=[Option(value=f["id"], label=f["name"], note=f"v{f['version']} ({f.get('source', '?')})")
                             for f in found])],
                    "Ask the user to choose, then call build_install_plan again with package_id "
                    "(and source if it is not 'winget').")
            pkg_id, source, name = pick["id"], pick.get("source", "winget"), pick["name"]
        if a.version and source == "msstore":
            raise ToolError("INVALID_COMBINATION", "Version pinning is not supported for Microsoft Store packages.",
                            "Omit 'version' or choose a package from the 'winget' source.")
        if a.workloads:
            warnings.append("'workloads' is only used for Visual Studio and was ignored.")
        if source == "winget":
            warnings.append("Some installers need administrator rights; if so, a UAC prompt will appear on screen.")

    admin = winget.is_admin()
    if admin is False:
        warnings.append("The MCP server is not elevated, so it cannot click UAC prompts - the user must approve them.")

    argv = winget.build_install_argv(pkg_id, source, a.version, override)
    plan = store.add(name=name, package_id=pkg_id, source=source, version=a.version, argv=argv,
                     preview=_preview(argv), warnings=warnings, est_duration=est, expected_workloads=components)
    return PlanOut(
        status="ready_for_confirmation", plan_id=plan.plan_id,
        package=PackageInfo(name=name, id=pkg_id, source=source, version=a.version or "latest"),
        components=components, command_preview=plan.preview, warnings=warnings, estimated_duration=est,
        running_as_admin=admin, confirmation_question=f"Install {name} now? ({est})",
        next_step="Show this plan to the user. ONLY after an explicit yes, call start_install(plan_id, confirm=true).")
