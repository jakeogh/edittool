#!/usr/bin/env python3
# -*- coding: utf8 -*-

# pylint: disable=too-many-branches               # [R0912]
# pylint: disable=too-many-statements             # [R0915]
# pylint: disable=too-many-arguments              # [R0913]
# pylint: disable=too-many-locals                 # [R0914]
# pylint: disable=no-member # sh
from __future__ import annotations

import errno
import logging
import os
import pty
import select
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from signal import SIG_DFL
from signal import SIGPIPE
from signal import signal

import black
import click
import hs
from asserttool import ic
from asserttool import icp
from asserttool import not_root
from black import Mode
from black import TargetVersion
from byte_vector_replacer import GuardFoundError
from byte_vector_replacer import byte_vector_replacer
from byte_vector_replacer import get_pairs
from click_default_group import DefaultGroup
from clicktool import click_add_options
from clicktool import click_global_options
from clicktool import tvicgvd
from configtool import click_read_config
from eprint import eprint
from gittool import unstaged_commits_exist
from globalverbose import gvd
from hashtool import hash_file
from hs import CommandNotFound
from hs import ErrorReturnCode_1
from isort import Config
from isort import api
from isort import exceptions
from licenseguesser import build_license_list
from portagetool import package_atom_installed
from python_black_insert_magic_comma import insert_commas
from unmp import unmp
from walkup_until_found import walkup_until_found
from with_chdir import chdir

logging.basicConfig(level=logging.INFO)

signal(SIGPIPE, SIG_DFL)


CFG, CONFIG_MTIME = click_read_config(
    click_instance=click,
    app_name="edittool",
)


# https://github.com/mitsuhiko/click/issues/441
CONTEXT_SETTINGS = dict(default_map=CFG)
# dict(help_option_names=['--help'],
#     terminal_width=shutil.get_terminal_size((80, 20)).columns)


ic(CFG)


def refresh_git_index(directory: Path) -> None:
    """Reconcile the index's stat data with the working tree.

    git diff-index answers from stat information, so a file an editor rewrote
    without changing it looks modified until the index is refreshed. Asking
    before refreshing gets an answer about mtimes rather than about content,
    and the answer is that everything just opened has changed.

    Exits non-zero when entries needed updating, which is the ordinary case.
    """
    subprocess.run(
        ["git", "update-index", "--refresh"],
        cwd=directory,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def staged_changes_exist(directory: Path) -> bool:
    """Whether the index holds anything to commit.

    git commit exits non-zero on an empty commit, so committing without
    asking turns a run that had nothing to do into a failure.
    """
    return (
        subprocess.run(
            ["git", "diff", "--cached", "--quiet"],
            cwd=directory,
        ).returncode
        != 0
    )


def append_line_to_readme(*, line: str, readme: Path):
    with open(readme, "a", encoding="utf8") as fh:
        fh.write(line)


def tty_capture(cmd, bytes_input):
    """Capture the output of cmd with bytes_input to stdin,
    with stdin, stdout and stderr as TTYs.

    Based on Andy Hayden's gist:
    https://gist.github.com/hayd/4f46a68fc697ba8888a7b517a414583e
    """
    mo, so = pty.openpty()  # provide tty to enable line-buffering
    me, se = pty.openpty()
    mi, si = pty.openpty()

    p = subprocess.Popen(
        cmd,
        bufsize=1,
        stdin=si,
        stdout=so,
        stderr=se,
        close_fds=True,
    )
    for fd in [so, se, si]:
        os.close(fd)
    os.write(mi, bytes_input)

    timeout = 0.04  # seconds
    readable = [mo, me]
    result = {mo: b"", me: b""}
    try:
        while readable:
            ready, _, _ = select.select(
                readable,
                [],
                [],
                timeout,
            )
            for fd in ready:
                try:
                    data = os.read(fd, 512)
                except OSError as e:
                    if e.errno != errno.EIO:
                        raise
                    # EIO means EOF on some systems
                    readable.remove(fd)
                else:
                    if not data:  # EOF
                        readable.remove(fd)
                    result[fd] += data

    finally:
        for fd in [mo, me, mi]:
            os.close(fd)
        if p.poll() is None:
            p.kill()
        p.wait()

    return result[mo], result[me]


def parse_sh_var(*, item, var_name):
    if f'{var_name}="' in item:
        result = item.split("=")[-1].strip('"').strip("'")
        return result


def parse_edit_config(
    *,
    path: Path,
):
    edit_config = walkup_until_found(
        path=path.parent,
        name=".edit_config",
    )
    # ic(edit_config)

    with open(edit_config, "r", encoding="utf8") as fh:
        edit_config_content = fh.read()

    # ic(edit_config_content)
    edit_config_content_list = edit_config_content.splitlines()
    # ic(edit_config_content)
    short_package = None
    group = None
    remote = None
    test_command_arg = None
    dont_reformat = None
    install_command = None
    skip_test = None
    for item in edit_config_content_list:
        # ic(item)
        if not short_package:
            short_package = parse_sh_var(item=item, var_name="short_package")
        if not group:
            group = parse_sh_var(item=item, var_name="group")
        if not remote:
            remote = parse_sh_var(item=item, var_name="remote")
        if not test_command_arg:
            test_command_arg = parse_sh_var(item=item, var_name="test_command_arg")
        if not dont_reformat:
            dont_reformat = parse_sh_var(item=item, var_name="dont_reformat")
        if not install_command:
            install_command = parse_sh_var(item=item, var_name="install_command")
        if not skip_test:
            skip_test = parse_sh_var(item=item, var_name="skip_test")

    ic(short_package)
    ic(group)
    ic(remote)
    ic(test_command_arg)
    ic(dont_reformat)
    ic(install_command)
    ic(skip_test)

    return (
        edit_config,
        short_package,
        group,
        remote,
        test_command_arg,
        dont_reformat,
        install_command,
        skip_test,
    )


def autogenerate_readme(
    *,
    path: Path,
):
    try:
        autogenerate_readme_script = walkup_until_found(
            path=path.parent,
            name=".autogenerate_readme.sh",
        )
    except FileNotFoundError as e:
        ic(e)
        return

    (
        edit_config,
        short_package,
        group,
        remote,
        test_command_arg,
        dont_reformat,
        install_command,
        skip_test,
    ) = parse_edit_config(
        path=path,
    )

    package_atom = f"{group}/{short_package}"
    if not package_atom_installed(package_atom):
        return

    with open(autogenerate_readme_script, "r", encoding="utf8") as fh:
        commands = [cmd.strip() for cmd in fh if cmd.strip()]
    ic(commands)

    readme_comment = (
        """<!--- NOTE! THIS FILE IS AUTOMATICALLY GENERATED, IF YOU ARE READING THIS, YOU ARE EDITING THE WRONG FILE --->"""
        + "\n"
    )

    readme_md = autogenerate_readme_script.parent / Path("README.md")
    ic(readme_md)

    description_md = autogenerate_readme_script.parent / Path(".description.md")
    ic(description_md)

    install_md = autogenerate_readme_script.parent / Path(".install.md")
    ic(install_md)

    _postprocess_readme_script = autogenerate_readme_script.parent / Path(
        ".postprocess_readme.sh"
    )
    ic(_postprocess_readme_script)
    _validate_readme_script = autogenerate_readme_script.parent / Path(
        ".validate_readme.sh"
    )
    ic(_validate_readme_script)

    try:
        readme_md.unlink()
    except FileNotFoundError:
        pass

    with open(description_md, "r", encoding="utf8") as fh:
        append_line_to_readme(line=readme_comment, readme=readme_md)
        append_line_to_readme(line=fh.read(), readme=readme_md)

    with open(install_md, "r", encoding="utf8") as fh:
        append_line_to_readme(line=fh.read(), readme=readme_md)

    append_line_to_readme(line="### Examples:\n", readme=readme_md)
    # append_line_to_readme(line=f"```\n$ {short_package}\n", readme=readme_md)
    append_line_to_readme(line="```", readme=readme_md)

    # test_command = hs.Command(short_package)
    # ic(test_command)
    # test_command = test_command.bake(test_command_arg)
    # ic(test_command)
    # with open(readme_md, "a", encoding="utf8") as fh:
    #    test_command(_err=fh, _ok_code=[0, 1])

    tty = False
    for command in commands[1:]:
        icp(command)
        if tty:
            # out, err = tty_capture(command, b'')
            append_line_to_readme(line=f"\n$ {command}\n", readme=readme_md)
            ic(command)

            # colorpipe needs to be inserted after the last |
            _command_split = command.split("|")
            ic(_command_split)
            _command_split[-1] = "colorpipe " + _command_split[-1]
            ic(_command_split)
            _command = " | ".join(_command_split)
            icp(_command)
            # os.system("colorpipe " + command + " >> " + readme.as_posix())
            os.system(_command + " >> " + readme_md.as_posix())

            tty = False
            # ic(out, err)
            continue
        if command == "#tty:":
            tty = True
            continue

        if command == "# <br>":
            result = ("\n", readme_md)
        elif command.startswith("#"):
            result = (f"\n$ {command}", readme_md)
        else:
            result = (f"\n$ {command}\n", readme_md)
        icp(result)

        _result = {"line": result[0], "readme": result[1]}
        append_line_to_readme(**_result)

        with open(readme_md, "a", encoding="utf8") as fh:
            popen_instance = subprocess.Popen(
                command,
                stdout=fh,
                stderr=fh,
                shell=True,
            )
            output, errors = popen_instance.communicate()
            exit_code = popen_instance.returncode
            ic(output, errors, exit_code)

    append_line_to_readme(line="\n```\n", readme=readme_md)
    if _postprocess_readme_script.exists():
        _postprocess_readme_command = hs.Command(_postprocess_readme_script)
        _postprocessed_readme = _postprocess_readme_command(
            hs.Command("cat")(readme_md)
        )
        # ic(_postprocessed_readme)
        with open(readme_md, "w", encoding="utf8") as fh:
            fh.write(str(_postprocessed_readme))
    if _validate_readme_script.exists():
        _validate_readme_command = hs.Command(_validate_readme_script)
        _postprocessed_readme = _validate_readme_command(hs.Command("cat")(readme_md))
        # ic(_postprocessed_readme)
        with open(readme_md, "w", encoding="utf8") as fh:
            fh.write(str(_postprocessed_readme))
    if unstaged_commits_exist(readme_md):
        hs.git.status(_out=sys.stdout, _err=sys.stderr)
        hs.git.add(readme_md)
        # hs.git.commit("-m", "autoupdate README.md")
        hs.git.status(_out=sys.stdout, _err=sys.stderr)

    return


def run_pylint(
    *,
    path: Path,
    ignore_pylint: bool,
):
    icp(f"running pylint {path=}")
    os.system("pwd")
    # p ylint: disable=too-many-function-args
    # git_py_files = " ".join(hs.Command("git")("ls-files", "*.py").strip().split("\n"))

    # git_py_files = [
    #    Path(f).resolve()
    #    for f in hs.Command("git")("ls-files", "*.py").strip().split("\n")
    #    if f
    # ]

    # icp(git_py_files)
    # p ylint: enable=too-many-function-args
    pylint_command = hs.Command("pylint")
    pylint_command.bake("--errors-only")
    # pylint_command.bake("--output-format=colorized", git_py_files)
    pylint_command.bake("--output-format=colorized")
    # Debug: check exception hierarchy
    test_exc = hs.ErrorReturnCode_1("test", b"", b"")
    print(f"isinstance check: {isinstance(test_exc, hs.ErrorReturnCode)}")
    print(f"ErrorReturnCode_1.__bases__: {hs.ErrorReturnCode_1.__bases__}")
    print(f"ErrorReturnCode id: {id(hs.ErrorReturnCode)}")
    print(f"ErrorReturnCode_1 base id: {id(hs.ErrorReturnCode_1.__bases__[0])}")

    try:
        pylint_result = pylint_command(path, _ok_code=[0])
        icp(pylint_result)
        hs.Command("grep")(
            "--color",
            "-E",
            ": E|$",
            _out=sys.stdout,
            _err=sys.stderr,
            _in=pylint_result,
            _ok_code=[0, 1],
        )
        # _in=pylint_result.stdout,

    except hs.ErrorReturnCode as e:
        ic(e.exit_code)
        hs.Command("grep")(
            "--color",
            "-E",
            ": E|$",
            _out=sys.stdout,
            _err=sys.stderr,
            _in=e.stdout,
        )
        exit_code = e.exit_code
        if (exit_code & 0b00011) > 0:
            ic("pylint returned an error or worse, exiting")
            if not ignore_pylint:
                sys.exit(exit_code)


def run_byte_vector_replacer(
    *,
    ctx,
    path: Path,
) -> None:
    return
    pair_dict = get_pairs()
    try:
        byte_vector_replacer(path=path, pair_dict=pair_dict)
    except GuardFoundError as e:
        ic(e)


def create_strict_config_isort(**kwargs) -> Config:
    """
    Create an isort Config with strict formatting rules.

    Returns:
        Config with trailing comma, force single line imports, and combine star enabled
    """
    return Config(
        use_parentheses=True,
        include_trailing_comma=True,
        force_single_line=True,
        combine_star=True,
        **kwargs,
    )


def isort_path(
    path: Path,
    *,
    check_only: bool = False,
    show_diff: bool = False,
    config: None | Config = None,
) -> dict[str, bool]:
    """
    Run isort on a file or directory.

    Args:
        path: File or directory to sort
        check_only: If True, only check without modifying files
        show_diff: If True, print diffs of changes
        config: Optional isort Config object for custom settings

    Returns:
        Dict mapping file paths to whether they were modified (or would be if check_only=True)
    """
    results = {}
    config = create_strict_config_isort()

    if not path.exists():
        raise FileNotFoundError(f"Path does not exist: {path}")

    # Get config or use default
    cfg = config or Config()

    if path.is_file():
        files = [path]
    else:
        # Recursively find Python files
        files = sorted(path.rglob("*.py"))

    for file_path in files:
        try:
            if check_only:
                # Check if file would be reformatted
                results[str(file_path)] = api.check_file(
                    file_path, config=cfg, show_diff=show_diff
                )
            else:
                # Sort the file in place
                results[str(file_path)] = api.sort_file(
                    file_path, config=cfg, show_diff=show_diff
                )
        except exceptions.ISortError as e:
            print(f"Error processing {file_path}: {e}")
            results[str(file_path)] = False

    return results


def create_strict_mode_black(**kwargs) -> Mode:
    """
    Create a black Mode with strict formatting rules.

    Returns:
        Mode with trailing comma and other strict settings
    """
    return Mode(
        target_versions={
            TargetVersion.PY38,
            TargetVersion.PY39,
            TargetVersion.PY310,
            TargetVersion.PY311,
            TargetVersion.PY312,
        },
        line_length=88,
        string_normalization=True,
        is_pyi=False,
        magic_trailing_comma=True,
        **kwargs,
    )


def black_path(
    path: Path,
    *,
    check_only: bool = False,
    mode: None | Mode = None,
) -> dict[str, bool]:
    """
    Run black on a file or directory.

    Args:
        path: File or directory to format
        check_only: If True, only check without modifying files
        mode: Optional black Mode object for custom settings

    Returns:
        Dict mapping file paths to whether they were modified (or would be if check_only=True)
    """
    insert_commas(
        path=path,
        backup=False,
        min_args=3,
        min_params=2,
        include_defs=True,
    )
    results = {}

    if not path.exists():
        raise FileNotFoundError(f"Path does not exist: {path}")

    # Get mode or use default
    fmt_mode = mode or create_strict_mode_black()

    if path.is_file():
        files = [path]
    else:
        # Recursively find Python files
        files = sorted(path.rglob("*.py"))

    for file_path in files:
        try:
            # Read the file
            with open(file_path, "r", encoding="utf-8") as f:
                src_contents = f.read()

            # Format the code
            try:
                dst_contents = black.format_file_contents(
                    src_contents, fast=False, mode=fmt_mode
                )
                changed = src_contents != dst_contents

                if changed and not check_only:
                    # Write back the formatted code
                    with open(file_path, "w", encoding="utf-8") as f:
                        f.write(dst_contents)

                results[str(file_path)] = changed

            except black.NothingChanged:
                results[str(file_path)] = False

        except Exception as e:
            print(f"Error processing {file_path}: {e}")
            results[str(file_path)] = False

    return results


# def black_path(
#    path: Path,
# ) -> None:
#    icp(path)
#    insert_commas(
#        path=path,
#        backup=False,
#        min_args=3,
#        min_params=2,
#        include_defs=True,
#    )
#    guard = b"# disable: black\n"
#    ic(guard)
#    if guard in path.read_bytes():
#        ic(f"skipping black, found guard: {guard!r}")
#        return
#        # raise GuardFoundError(path.as_posix(), guard)
#
#    hs.black(
#        path,
#        _out=sys.stdout,
#        _err=sys.stderr,
#        _in=sys.stdin,
#    )  # https://github.com/psf/black


def autoformat_python(
    path: Path,
    skip_black: bool,
    skip_isort: bool,
):
    if not skip_black:
        black_path(path=path)
    else:
        icp(f"{skip_black=}")
    if not skip_isort:
        isort_path(path=path)
        icp(f"done isorting {path=}")


def edit_file(
    *,
    ctx,
    path: Path,
    disable_change_detection: bool,
    ignore_pylint: bool,
    skip_pylint: bool,
    skip_isort: bool,
    skip_black: bool,
    skip_text_replace: bool,
    non_interactive: bool,
    ignore_exit_code: bool,
    autogen_readme: bool,
    commit_message: str,
) -> None:
    editor = None
    path = path.resolve()
    if not path.is_file():
        eprint("ERROR:", path.as_posix(), "is not a regular file.")
        sys.exit(1)

    try:
        _editor = os.environ["EDITOR"]
    except KeyError:
        eprint(
            "WARNING: $EDITOR enviromental variable is not set. Defaulting to /usr/bin/vim"
        )
        _editor = "/usr/bin/vim"
    else:  # no exception happened
        if not Path(_editor).is_absolute():
            editor = shutil.which(_editor)
            eprint(
                "WARNING: $EDITOR is {}, which is not an absolute path. Resolving to {}".format(
                    _editor, editor
                )
            )
        else:
            editor = _editor
        del _editor

    ic(editor, path)

    project_folder = None
    group = None
    remote = None
    dont_reformat = None
    install_command = None
    skip_test = False
    try:
        (
            edit_config,
            short_package,
            group,
            remote,
            test_command_arg,
            dont_reformat,
            install_command,
            skip_test,
        ) = parse_edit_config(
            path=path,
        )
        project_folder = edit_config.parent
    except FileNotFoundError:
        if not path.as_posix().endswith(".ebuild"):
            icp("NO .edit_config found, and its not an ebuild, exiting...")
            return

    if dont_reformat:
        skip_isort = True
        skip_black = True

    if path.as_posix().endswith(".py"):
        autoformat_python(
            path=path,
            skip_black=skip_black,
            skip_isort=skip_isort,
        )

    if path.as_posix().endswith(".py"):
        if not skip_text_replace:
            icp("byte-vector-replace")
            run_byte_vector_replacer(
                ctx=ctx,
                path=path,
            )
            icp("end byte-vector-replace")
        else:
            icp("skipped byte-vectore-replace")

    if path.as_posix().endswith(".zig"):
        splint_command = hs.Command("zig")
        splint_result = splint_command(
            "fmt",
            path,
            _out=sys.stdout,
            _err=sys.stderr,
            _in=sys.stdin,
            _tee=True,
        )

    icp("calculating hash...")
    pre_edit_hash = hash_file(path=path, algorithm="sha3_256")
    icp(pre_edit_hash.hex())
    if not non_interactive:
        assert editor
        os.system(editor + " " + path.as_posix())
    post_edit_hash = hash_file(
        path=path,
        algorithm="sha3_256",
    )
    if pre_edit_hash != post_edit_hash:
        ic(
            "file changed:",
            path,
            pre_edit_hash,
            post_edit_hash,
        )
    # before asking: the editor rewrites the file on every :wq, and an
    # unrefreshed index reports that as a modification
    refresh_git_index(path.resolve().parent)
    if unstaged_commits_exist(
        path,
    ):
        ic("unstaged_commits_exist() returned True")
    else:
        ic("unstaged_commits_exist() returned False")
    if (
        (pre_edit_hash != post_edit_hash)
        or disable_change_detection
        or unstaged_commits_exist(path)
    ):
        if project_folder:
            os.chdir(project_folder)
            # with chdir(project_folder):

        ic(path.as_posix())
        hs.Command("chown")("user:user", path)  # fails if cant

        if path.as_posix().endswith(".py"):
            autoformat_python(
                path=path,
                skip_black=skip_black,
                skip_isort=skip_isort,
            )

            if not skip_pylint:
                run_pylint(
                    path=path,
                    ignore_pylint=ignore_pylint,
                )
                # Pylint should leave with following status code:
                #   * 0 if everything went fine
                # F * 1 if a fatal message was issued
                # E * 2 if an error message was issued
                # W * 4 if a warning message was issued
                # R * 8 if a refactor message was issued
                # C * 16 if a convention message was issued
                #   * 32 on usage error
                # status 1 to 16 will be bit-ORed

        elif path.as_posix().endswith(".ebuild"):
            with chdir(
                path.resolve().parent,
            ):
                hs.Command("ebuild")(path, "manifest")
                # A thin-manifest repo records DIST entries and nothing else,
                # so a package with no SRC_URI -- every live ebuild -- has no
                # Manifest to stage. One that stops existing is staged by the
                # git add -u below, which sees the deletion.
                _manifest = Path("Manifest")
                if _manifest.is_file():
                    hs.Command("git")("add", _manifest)
                hs.Command("git")("add", (path.name))
                # relative to the ebuild's directory, which is the cwd here.
                # path is the ebuild itself, so path / "files" named a child of
                # a file and could never exist
                _files = Path("files")
                if _files.is_dir():
                    hs.Command("git")("add", _files)
                # cd "${file_dirname}" # should already be here...
                # dev-util/pkgcheck and dev-util/pkgdev
                # try:
                #    hs.Command("repoman")(
                #        "fix",
                #        _out=sys.stdout,
                #        _err=sys.stderr,
                #        _in=sys.stdin,
                #        _ok_code=[0, 1],
                #    )
                # except hs.ErrorReturnCode_1 as e:
                #    ic(e)
                #    print(e.stdout)
                # try:
                #    hs.Command("repoman")(
                #        _out=sys.stdout, _err=sys.stderr, _in=sys.stdin, _ok_code=[0, 1]
                #    )
                # except hs.ErrorReturnCode_1 as e:
                #    ic(e)
                #    print(e.stdout)

                hs.Command("git")(
                    "add",
                    "-u",
                    _out=sys.stdout,
                    _err=sys.stderr,
                    _in=sys.stdin,
                )
                if staged_changes_exist(Path.cwd()):
                    hs.Command("git")(
                        "commit",
                        "--verbose",
                        "-m",
                        commit_message,
                        _out=sys.stdout,
                        _err=sys.stderr,
                        _in=sys.stdin,
                    )
                else:
                    icp("nothing staged, skipping commit")
                hs.Command("git")(
                    "pull",
                    "origin",
                    "master",
                    "--rebase",
                    _out=sys.stdout,
                    _err=sys.stderr,
                    _in=sys.stdin,
                )
                hs.Command("git")(
                    "push",
                    _out=sys.stdout,
                    _err=sys.stderr,
                    _in=sys.stdin,
                )
                hs.Command("sudo")(
                    "emaint",
                    "sync",
                    "-A",
                    _fg=True,
                )
                sys.exit(0)

        elif path.as_posix().endswith(".c"):
            splint_command = hs.Command("splint")
            _ = splint_command(
                path,
                _out=sys.stdout,
                _err=sys.stderr,
                _in=sys.stdin,
                _tee=True,
                _ok_code=[0, 1],
            )

        elif path.as_posix().endswith(".zig"):
            splint_command = hs.Command("zig")
            _ = splint_command(
                "fmt",
                path,
                _out=sys.stdout,
                _err=sys.stderr,
                _in=sys.stdin,
                _tee=True,
            )

        elif path.as_posix().endswith(".sh"):
            shellcheck_command = hs.Command("shellcheck")
            _ = shellcheck_command(
                path,
                _out=sys.stdout,
                _err=sys.stderr,
                _in=sys.stdin,
                _tee=True,
                _ok_code=[0, 1],
            )  # TODO

        ic(os.getcwd())
        if autogen_readme:
            autogenerate_readme(
                path=path,
            )
        command = hs.Command("git")("diff", _out=sys.stdout, _err=sys.stderr)

        hs.Command("git")("add", path)  # covered below too
        hs.Command("git")("add", "-u")  # all tracked files

        unstaged_changes_exist_command = hs.Command("git")
        unstaged_changes_exist_command_result = unstaged_changes_exist_command(
            "diff-index", "HEAD", "--"
        )
        print(unstaged_changes_exist_command_result)
        if path.as_posix() in unstaged_changes_exist_command_result:
            hs.Command("git")("add", path)

        try:
            hs.Command("git")("diff", "--cached")
        except UnicodeDecodeError as e:
            # this may happen when a file has ANSI color codes for example
            icp(e)

        _need_to_commit = False
        try:
            staged_but_uncomitted_changes_exist_command = hs.Command("git")(
                "diff", "--cached", "--exit-code"
            )
            ic(staged_but_uncomitted_changes_exist_command)
        except ErrorReturnCode_1:
            _need_to_commit = True

        if _need_to_commit:
            icp("committing")
            hs.Command("git")("add", "-u")  # all tracked files
            hs.Command("git")(
                "commit",
                "--verbose",
                "-m",
                commit_message,
                _out=sys.stdout,
                _err=sys.stderr,
            )

            icp(group)
            icp(short_package)

            if install_command:
                icp(install_command)
                os.system(install_command)
            else:
                hs.Command("sudo")(
                    "portagetool",
                    "--verbose",
                    "install",
                    "--oneshot",
                    f"{group}/{short_package}",
                    _fg=True,
                )
            if not skip_test:
                try:
                    help_command = hs.Command(short_package)
                except CommandNotFound as e:
                    ic(e)
                else:
                    try:
                        _ = help_command(
                            test_command_arg,
                            _out=sys.stdout,
                            _err=sys.stderr,
                            _in=sys.stdin,
                        )
                    except ErrorReturnCode_1 as e:
                        if ignore_exit_code:
                            ic(e)
                        else:
                            ic(ignore_exit_code)
                            raise e


@click.group(
    context_settings=CONTEXT_SETTINGS,
    cls=DefaultGroup,
    default="edit",
    default_if_no_args=True,
)
@click_add_options(click_global_options)
@click.pass_context
def cli(
    ctx,
    verbose_inf: bool,
    dict_output: bool,
    verbose: bool = False,
):
    tty, verbose = tvicgvd(
        ctx=ctx,
        verbose=verbose,
        verbose_inf=verbose_inf,
        ic=ic,
        gvd=gvd,
    )


@cli.command()
@click.argument("paths", type=click.Path(path_type=Path), nargs=-1)
@click_add_options(click_global_options)
@click.pass_context
def isort(
    ctx,
    paths: tuple[Path, ...],
    verbose_inf: bool,
    dict_output: bool,
    verbose: bool = False,
):
    not_root()
    tty, verbose = tvicgvd(
        ctx=ctx,
        verbose=verbose,
        verbose_inf=verbose_inf,
        ic=ic,
        gvd=gvd,
    )
    for path in paths:
        isort_path(path=path)
        icp(f"done isorting {path=}")


@cli.command()
@click.argument("paths", type=click.Path(path_type=Path), nargs=-1)
@click.option("--apps-folder", type=str, required=True)
@click.option("--gentoo-overlay-repo", type=str, required=True)
@click.option("--github-user", type=str, required=True)
@click.option(
    "--license",
    type=click.Choice(build_license_list()),
    default="ISC",
)
@click.option("--disable-change-detection", is_flag=True)
@click.option("--ignore-pylint", is_flag=True)
@click.option("--non-interactive", is_flag=True)
@click.option("--skip-isort", is_flag=True)
@click.option("--skip-black", is_flag=True)
@click.option("--skip-pylint", is_flag=True)
@click.option("--skip-text-replace", is_flag=True)
@click.option("--ignore-exit-code", is_flag=True)
@click.option("--ignore-checks", "skip_code_checks", is_flag=True)
@click.option("--autogen-readme", is_flag=True)
@click.option("--commit-message", default="auto-commit")
@click_add_options(click_global_options)
@click.pass_context
def edit(
    ctx,
    paths: Sequence[Path],
    apps_folder: str,
    gentoo_overlay_repo: str,
    github_user: str,
    license: str,
    verbose_inf: bool,
    disable_change_detection: bool,
    ignore_pylint: bool,
    non_interactive: bool,
    skip_isort: bool,
    skip_black: bool,
    skip_text_replace: bool,
    ignore_exit_code: bool,
    skip_pylint: bool,
    skip_code_checks: bool,
    autogen_readme: bool,
    dict_output: bool,
    commit_message: str,
    verbose: bool = False,
):
    if not verbose:
        ic.disable()

    not_root()
    tty, verbose = tvicgvd(
        ctx=ctx,
        verbose=verbose,
        verbose_inf=verbose_inf,
        ic=ic,
        gvd=gvd,
    )

    if skip_code_checks:
        skip_isort = True
        skip_pylint = True

    if paths:
        iterator = paths
    else:
        iterator = unmp(
            valid_types=[
                bytes,
            ],
        )

    for index, path in enumerate(iterator):
        icp(index, path)
        _path = Path(os.fsdecode(path))
        if not _path.is_file():
            eprint("ERROR:", _path.as_posix(), "is not a regular file.")
            sys.exit(1)

    width, height = shutil.get_terminal_size((80, 20))
    for _ in range(height):
        print("")

    for index, path in enumerate(iterator):
        icp(index, path)
        _path = Path(os.fsdecode(path))

        edit_file(
            ctx=ctx,
            path=_path,
            disable_change_detection=disable_change_detection,
            ignore_pylint=ignore_pylint,
            skip_pylint=skip_pylint,
            skip_isort=skip_isort,
            skip_black=skip_black,
            skip_text_replace=skip_text_replace,
            non_interactive=non_interactive,
            ignore_exit_code=ignore_exit_code,
            autogen_readme=autogen_readme,
            commit_message=commit_message,
        )


@cli.command()
@click.argument("path", type=click.Path(path_type=Path), nargs=1)
@click_add_options(click_global_options)
@click.pass_context
def generate_readme(
    ctx,
    path: Path,
    verbose_inf: bool,
    dict_output: bool,
    verbose: bool = False,
):
    if not verbose:
        ic.disable()

    not_root()
    tty, verbose = tvicgvd(
        ctx=ctx,
        verbose=verbose,
        verbose_inf=verbose_inf,
        ic=ic,
        gvd=gvd,
    )

    path = Path(os.fsdecode(path)).expanduser().resolve()
    if not path.is_file():
        eprint("ERROR:", path.as_posix(), "is not a regular file.")
        sys.exit(1)

    autogenerate_readme(path=path)
