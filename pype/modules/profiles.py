"""Profile command-line interface module.

This module provides the command-line interface for profile management:
- Profile validation and checking
- Software/tool version verification
- Resource path validation
- Profile information display

The module serves as the entry point for the 'pype profiles' command.

Example:
    pype profiles info
    pype profiles check my_profile
    pype profiles check my_profile --files
"""

import os
import subprocess
import sys

from pype.__config__ import (
    PYPE_DOCKER,
    PYPE_EDITOR,
    PYPE_LOGDIR,
    PYPE_SINGULARITY_CACHE,
    PYPE_TMP,
)
from pype.argparse import ArgumentParser, _SubParsersAction
from pype.logger import PypeLogger
from pype.misc import (
    create_template_directories,
    generate_uid,
    resolve_templates,
)
from pype.utils.overlay import _resolve_backend, set_build_context
from pype.utils.profiles import (
    Profile,
    check_profile_files,
    get_profiles,
    get_profiles_specs,
    print_checks,
    program_artifact_dirs,
    pull_profile_images,
    validate_all_programs,
)


def add_parser(
    subparsers: _SubParsersAction, module_name: str
) -> ArgumentParser:
    """Add profile command parser."""
    return subparsers.add_parser(
        module_name,
        help="Manage execution profiles",
        description="Configure and validate execution environments",
        add_help=False,
    )


def profiles_args(parser, argv):
    lastparsers = parser.add_subparsers(dest="profile")
    lastparsers.add_parser(
        "info", add_help=False, help="Retrieve details from available profiles"
    )
    lastparsers.add_parser(
        "check", add_help=False, help="Check if a profile is valid"
    )
    lastparsers.add_parser(
        "edit", add_help=False, help="Edit a profile to adjust files paths"
    )
    lastparsers.add_parser(
        "install_programs",
        add_help=False,
        help="Pull containers and install conda envs for a profile",
    )
    lastparsers.add_parser(
        "build", add_help=False, help="Build profile from a .yaml.spec file"
    )
    lastparsers.add_parser(
        "audit",
        add_help=False,
        help="Show which snippets use each profile entry",
    )
    args, extra = parser.parse_known_args(argv)
    profiles_list = get_profiles({})
    profile_specs_list = get_profiles_specs({})
    if args.profile == "info":
        info_profiles(lastparsers, profiles_list, extra)
    elif args.profile == "check":
        check_profiles(lastparsers, profiles_list, extra)
    elif args.profile == "edit":
        edit_profiles(lastparsers, profiles_list, extra)
    elif args.profile == "install_programs":
        install_programs_profiles(lastparsers, profiles_list, extra)
    elif args.profile == "build":
        build_profiles(lastparsers, profile_specs_list, extra)
    elif args.profile == "audit":
        audit_profiles(lastparsers, profiles_list, extra)
    else:
        parser.print_help()


def profiles(subparsers, module_name, argv, profile):
    profiles_args(add_parser(subparsers, module_name), argv)


def edit_profiles(parser, profiles_list, argv):
    subparser = parser.add_parser("edit", add_help=False)
    subparser.add_argument(
        "name",
        action="store",
        choices=profiles_list.keys(),
        help="Name of profile to edit",
    )
    args = subparser.parse_args(argv)
    profile = profiles_list[args.name]
    subprocess.run([PYPE_EDITOR, profile.__path__])


def check_profiles(parser, profiles_list, argv):
    subparser = parser.add_parser("check", add_help=False)
    subparser.add_argument(
        "name",
        action="store",
        choices=profiles_list.keys(),
        help="Name of profile to check",
    )
    subparser.add_argument(
        "-f",
        "--files",
        dest="files",
        action="store_true",
        help="Check only the Profile files",
    )
    subparser.add_argument(
        "-p",
        "--programs",
        dest="programs",
        action="store_true",
        help="Check only the Profile programs",
    )
    subparser.add_argument(
        "--log",
        dest="log",
        type=str,
        default=PYPE_LOGDIR,
        help=(
            "Path used to write the profile check logs. Default %s"
            % PYPE_LOGDIR
        ),
    )
    args = subparser.parse_args(argv)
    profile = profiles_list[args.name]

    # Create logger for validation
    log = PypeLogger(
        f"{args.name}_profile_check", path=args.log, profile=profile
    )

    if args.files == args.programs:
        files = True
        programs = True
    else:
        files = args.files
        programs = args.programs
    if files is True:
        files_check = check_profile_files(profiles_list[args.name], log)
        print_checks(files_check, profile.files)
    if programs is True:
        programs_check = validate_all_programs(profile, log)
        print_checks(programs_check, profile.programs)


def info_profiles(parser, profiles_list, argv):
    subparser = parser.add_parser("info", add_help=False)
    subparser.add_argument(
        "-p",
        "--profile",
        dest="profile",
        action="store",
        choices=profiles_list.keys(),
        help="Print details of a selected profile",
    )
    subparser.add_argument(
        "-a", "--all", dest="all", action="store_true", help="List all profiles"
    )
    args = subparser.parse_known_args(argv)[0]
    if args.all:
        for profile in profiles_list:
            print(
                "%s:\t%s"
                % (profile, profiles_list[profile].info["description"])
            )
    elif args.profile:
        used_profile = args.profile
        if used_profile in profiles_list.keys():
            profiles_list[used_profile].describe()
    else:
        subparser.print_help()


class _SimpleLogger:
    class Log:
        @staticmethod
        def info(msg):
            print(f"  {msg}")

        @staticmethod
        def warning(msg):
            print(f"  WARN  {msg}")

        @staticmethod
        def error(msg):
            print(f"  ERROR: {msg}")

        @staticmethod
        def debug(msg):
            pass

    log = Log()


def _run_pull(profile, force, log, storage_backend=None):
    """Pull containers and create conda envs for a profile, print results."""
    results = pull_profile_images(
        profile,
        PYPE_SINGULARITY_CACHE,
        PYPE_DOCKER,
        PYPE_TMP,
        log,
        force=force,
        conda_exec=None,  # falls back to PYPE_CONDA env var
        create_conda_envs=True,  # always create missing envs
        storage_backend=storage_backend,
    )
    success = failed = skipped = 0
    for prog, result in results.items():
        if result["success"]:
            success += 1
            tag = "OK  "
        elif "skipped" in result["message"].lower():
            skipped += 1
            tag = "SKIP"
        else:
            failed += 1
            tag = "FAIL"
        print(f"  {tag} {prog:30} {result['message']}")
    print(f"  {success} ok, {skipped} skipped, {failed} failed")
    return failed


def install_programs_profiles(parser, profiles_list, argv):
    """Pull container images and create conda environments for a profile.

    Uses cache/tmp/conda paths from pype config (PYPE_SINGULARITY_CACHE,
    PYPE_TMP, PYPE_CONDA). Skips programs that are already available unless
    --force is given.

    Args:
        parser: Argument subparsers object
        profiles_list: Dict of available profiles
        argv: Command-line arguments
    """
    subparser = parser.add_parser("install_programs", add_help=False)
    subparser.add_argument(
        "name",
        action="store",
        choices=profiles_list.keys(),
        help="Name of profile to install programs for",
    )
    subparser.add_argument(
        "--force",
        dest="force",
        action="store_true",
        help="Re-pull images / recreate conda envs even if they already exist",
    )
    args = subparser.parse_args(argv)
    profile = profiles_list[args.name]

    print(f"Profile: {args.name}")
    print("=" * 80)
    failed = _run_pull(profile, args.force, _SimpleLogger())
    if failed:
        sys.exit(1)


def audit_profiles(parser, profiles_list, argv):
    """Show which snippets reference each entry in a profile.

    For every file, variable, and program key defined in the profile, counts
    (or lists with --all) the snippets that reference it via profile_vars /
    namespaces as reported by get_snippet_interface.

    Args:
        parser: Argument subparsers object
        profiles_list: Dict of available profiles
        argv: Command-line arguments
    """
    from pype.modules.snippets import PYPE_SNIPPETS_MODULES
    from pype.utils.introspect import get_snippet_interface

    subparser = parser.add_parser("audit", add_help=False)
    subparser.add_argument(
        "name",
        action="store",
        choices=profiles_list.keys(),
        help="Name of profile to audit",
    )
    subparser.add_argument(
        "--all",
        dest="all",
        action="store_true",
        help="List snippet names per entry instead of counts",
    )
    args = subparser.parse_args(argv)
    profile = profiles_list[args.name]

    files_usage = {k: [] for k in profile.files}
    vars_usage = {k: [] for k in profile.variables}
    progs_usage = {k: [] for k in profile.programs}

    for snippet_name, snippet_module in PYPE_SNIPPETS_MODULES.items():
        try:
            iface = get_snippet_interface(snippet_module, snippet_name)
        except Exception:
            continue
        for key in iface.profile_vars:
            if key in files_usage:
                files_usage[key].append(snippet_name)
            if key in vars_usage:
                vars_usage[key].append(snippet_name)
        for key in iface.namespaces:
            if key in progs_usage:
                progs_usage[key].append(snippet_name)

    def _print_section(title, usage):
        if not usage:
            return
        print(f"\n{title}:")
        for key, snippets in sorted(usage.items()):
            if args.all:
                detail = ", ".join(sorted(snippets)) if snippets else "(unused)"
                print(f"  {key}: {detail}")
            else:
                print(f"  {key}: {len(snippets)} snippet(s)")

    print(f"Profile: {args.name}")
    print("=" * 60)
    _print_section("Files", files_usage)
    _print_section("Variables", vars_usage)
    _print_section("Programs", progs_usage)


def build_profiles(parser, profiles_specs_list, argv):
    """Build a profile from a .yaml.spec file.

    Executes three phases in order:
    1. Pull containers/conda envs defined in the spec's programs section.
    2. Build reference files by running snippets in topological dependency order,
       skipping any steps whose result files already exist (resumable).
    3. Write the output .yaml profile co-located with the .yaml.spec file.

    Args:
        parser: Argument subparsers object
        profiles_specs_list: Dict of available ProfileSpec objects
        argv: Command-line arguments (after the 'build' subcommand token)
    """
    # lazy imports: pipeline.py → modules/snippets → modules/profiles (circular at module level)
    from pype.modules.snippets import PYPE_SNIPPETS_MODULES
    from pype.utils.pipeline import (
        PipelineItem,
        arg_dict_to_str,
        normalize_arguments,
    )

    subparser = parser.add_parser("build", add_help=False)
    subparser.add_argument(
        "name",
        action="store",
        choices=profiles_specs_list.keys(),
        help="Name of profile spec to build",
    )
    subparser.add_argument(
        "--force",
        dest="force",
        action="store_true",
        help="Re-pull images even if they already exist",
    )
    subparser.add_argument(
        "--log",
        dest="log",
        type=str,
        default=PYPE_LOGDIR,
        help=(
            "Path used to write the profile build logs. Default %s"
            % PYPE_LOGDIR
        ),
    )
    # Phase 1 of arg parsing: identify the spec before adding spec-specific args
    args_partial, _ = subparser.parse_known_args(argv)
    spec = profiles_specs_list[args_partial.name]

    # Auto-discover required args by scanning %(key)s refs in the spec (same pattern as pipelines).
    # info.arguments provides optional descriptions only — it does not define which args exist.
    # Guard against collision with built-in flags (name, force) by checking registered dests.
    arg_descriptions = {}
    if isinstance(getattr(spec, "info", None), dict):
        arg_descriptions = spec.info.get("arguments", {})
    registered_dests = {a.dest for a in subparser._actions}
    for arg_name in spec.user_arguments():
        if arg_name in registered_dests:
            continue  # already a built-in flag; value comes from args.<arg_name>
        subparser.add_argument(
            f"--{arg_name}",
            dest=arg_name,
            required=True,
            metavar=arg_name.upper(),
            help=arg_descriptions.get(arg_name, f"{arg_name}"),
        )

    # Phase 2: parse everything now that spec-specific args are registered
    args = subparser.parse_args(argv)

    # Build template_vars: CLI args + spec variables + resolved template_paths templates.
    # Mirrors the run.py pattern: resolve_templates() expands template fields in
    # template_paths (e.g. variants_dir template "%(ref_dir)s/variants") against
    # user-supplied CLI args, producing derived paths without touching PipelineItem.

    cli_vars = {
        arg_name: getattr(args, arg_name) for arg_name in spec.user_arguments()
    }
    spec_vars = {}
    for k, v in getattr(spec, "variables", {}).items():
        if isinstance(v, str):
            try:
                spec_vars[k] = v % cli_vars
            except (KeyError, TypeError):
                spec_vars[k] = v
        else:
            spec_vars[k] = v
    resolved = resolve_templates(spec, cli_vars)
    template_vars = {**spec_vars, **cli_vars, **resolved}

    # Pre-create directories from info.template_paths before any snippet runs.
    # Uses the same format and function as pype/modules/run.py.
    template_paths = {}
    if isinstance(getattr(spec, "info", None), dict):
        template_paths = spec.info.get("template_paths", {}) or {}
    if template_paths:
        create_template_directories(template_vars, template_paths)

    # --- Step 1: Write partial profile (empty files, programs paths substituted) ---
    # Writing first ensures pull_profile_images works on resolved paths (e.g. conda
    # env path %(conda_envs_dir)s/myenv is substituted before the env is created).
    # This also resolves the chicken-and-egg: snippets need a real Profile object for
    # namespace setup; the partial yaml is that profile.
    out_path = spec.write_profile({}, template_vars)
    current_profile = Profile(out_path, spec.__name__)
    log = PypeLogger(
        f"{args.name}_profile_check", path=args.log, profile=current_profile
    )
    log.log.info(f"Building profile : {args.name}")
    log.log.info(f"Output           : {spec.output_profile_path()}")

    set_build_context(profile=current_profile.__name__, run="build")
    backend = _resolve_backend(log)
    build_paths = program_artifact_dirs(current_profile)
    program_keys = [
        f"{current_profile.__name__}/programs/{k}"
        for k in current_profile.programs
    ]
    backend.prepare_build(build_paths, program_keys=program_keys)

    # --- Step 2: Pull containers / conda envs from the resolved profile ---
    log.log.info("Step 1: Pulling images and environments...")

    try:
        if _run_pull(current_profile, args.force, log, backend):
            sys.exit(1)

        # The build overlay held one volume per registered program so the
        # pull could see them. Pulling is done and new programs are staged;
        # holding them through the file steps leaves no room under the
        # instance's volume limit for the commands that run next.
        backend.cleanup()

        log.log.info("\nStep 2: Building reference files...")

        built_files = {}
        build_entries = spec._build_entries()

        for file_key in spec.build_order():
            entry = build_entries[file_key]
            build_def = entry.get("build", {})
            snippet_name = build_def.get("snippet")
            if not snippet_name:
                continue

            # Merge global template vars with this entry's source.urls if present
            step_vars = dict(template_vars)
            source_urls = entry.get("source", {}).get("urls")
            if source_urls:
                step_vars["source_urls"] = " ".join(source_urls)

            # Construct PipelineItem from the spec entry (reuses PipelineItemArguments + Argument)
            args_spec = build_def.get("args", {})
            item_dict = {
                "name": snippet_name,
                "type": "snippet",
                "arguments": normalize_arguments(args_spec),
                "depends_on": entry.get("depends_on", []),
            }
            item = PipelineItem(item_dict, PYPE_SNIPPETS_MODULES)

            # Resolve %(key)s template variables → {--flag: value} arg dict
            arg_dict = item.arguments.to_dict(step_vars)

            # SnippetMd uses return_args to map --flag → flag for results()
            results_arg_dict = arg_dict
            if hasattr(item.snippet, "return_args"):
                results_arg_dict = item.snippet.return_args(arg_dict)

            results_key = entry["target"]["results_key"]

            try:
                results = item.snippet.results(results_arg_dict)
            except Exception:
                results = {}

            result_paths = (
                list(results.values())
                if isinstance(results, dict)
                else [results]
            )

            # Skip check: all result files already exist → resume without re-running
            _skip_info = backend.check_outputs(
                [str(p) for p in result_paths if p]
            )
            if results and all(
                size is not None for size in _skip_info.values()
            ):
                output_path = results[results_key]
                log.log.info(
                    f"  SKIP {file_key} (results exist): {output_path}"
                )
                built_files[file_key] = output_path
                template_vars[file_key] = output_path
                spec.write_profile(built_files, template_vars)
                current_profile = Profile(out_path, spec.__name__)
                continue

            log.log.info(f"  RUN  {file_key} ({snippet_name})...")

            # Names whatever the snippet's own backend snapshots below.
            set_build_context(step=file_key)

            step_uid = "%s_%s" % (generate_uid(), snippet_name)
            log.add_log(step_uid)
            step_log = log.programs_logs[step_uid]
            tmp_subparsers = ArgumentParser(prog="pype").add_subparsers(
                dest="snippet"
            )
            arg_str = arg_dict_to_str(arg_dict, [])
            try:
                item.snippet.snippet(
                    tmp_subparsers, arg_str, current_profile, step_log
                )
            except Exception as e:
                log.log.error(f"{file_key}: {e}")
                sys.exit(1)

            if not results:
                log.log.error(f"{file_key}: could not determine result paths")
                sys.exit(1)

            file_info = backend.check_outputs(
                [str(p) for p in result_paths if p]
            )
            missing = [f for f, size in file_info.items() if size is None]
            empty = [f for f, size in file_info.items() if size == 0]
            if missing:
                log.log.error(
                    f"{file_key}: missing result files: {', '.join(missing)}"
                )
                sys.exit(1)
            if empty:
                log.log.error(
                    f"{file_key}: empty result files: {', '.join(empty)}"
                )

            output_path = results[results_key]
            log.log.info(f"  OK   {file_key}: {output_path}")
            built_files[file_key] = output_path
            template_vars[file_key] = output_path

            # Write updated profile and reload so the next snippet sees the new file path
            spec.write_profile(built_files, template_vars)
            current_profile = Profile(out_path, spec.__name__)

        # --- Step 3: Final profile write ---
        log.log.info("Step 3: Writing profile...")
        out_path = spec.write_profile(built_files, template_vars)
        log.log.info(f"  OK: {out_path}")

        # --- Step 4: Validate the written profile ---
        log.log.info("Step 4: Checking profile...")
        final_profile = Profile(out_path, spec.__name__)
        check_log = PypeLogger(
            f"{spec.__name__}_profile_check", PYPE_LOGDIR, final_profile
        )
        files_check = check_profile_files(final_profile, check_log)
        print_checks(files_check, final_profile.files)
        programs_check = validate_all_programs(final_profile, check_log)
        print_checks(programs_check, final_profile.programs)

        failed = [
            k
            for k, v in {**files_check, **programs_check}.items()
            if not v.get("success")
        ]
        if failed:
            log.log.info(f"Profile check failed: {', '.join(failed)}")
            sys.exit(1)

        log.log.info("Done.")
    finally:
        backend.cleanup()
