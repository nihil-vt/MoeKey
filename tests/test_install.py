import json
import os
import pty
import select
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bot

REPO = Path(__file__).resolve().parents[1]
MOEKEY = REPO / "moekey"
INSTALLER = REPO / "install.sh"

FAKE_DOCKER = r"""#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
log_path = os.environ["FAKE_DOCKER_LOG"]
with open(log_path, "a") as f:
    f.write(json.dumps(args) + "\n")

state_path = os.environ.get("FAKE_DOCKER_STATE")
state = {}
if state_path and os.path.exists(state_path):
    with open(state_path) as f:
        state = json.load(f)

if not args:
    sys.exit(1)
cmd = args[0]
if cmd == "info":
    sys.exit(1 if state.get("fail_info") else 0)
if cmd == "ps":
    if any(arg.startswith("name=") for arg in args):
        for item in state.get("filter_ids", []):
            print(item)
    else:
        for item in state.get("ps_ids", []):
            print(item)
    sys.exit(0)
if cmd == "inspect":
    fmt = ""
    target = ""
    i = 1
    while i < len(args):
        if args[i] == "--format" and i + 1 < len(args):
            fmt = args[i + 1]
            i += 2
        else:
            target = args[i]
            i += 1
    if "{{.Name}}|" in fmt:
        record = state.get("inspect", {}).get(target)
        if record is None:
            sys.exit(1)
        print(record)
    else:
        print(state.get("status_output", "State: running\nHealth: healthy\nImage: test\nStarted: now"))
    sys.exit(0)
if cmd == "pull":
    sys.exit(1 if state.get("fail_pull") else 0)
if cmd == "build":
    sys.exit(1 if state.get("fail_build") else 0)
if cmd == "run":
    sys.exit(1 if state.get("fail_run") else 0)
if cmd == "compose":
    if len(args) > 1 and args[1] == "version":
        sys.exit(0 if not state.get("fail_compose_version") else 1)
    if "up" in args and state.get("fail_compose_up"):
        sys.exit(1)
    sys.exit(0)
sys.exit(0)
"""


def write_executable(path, content):
    path.write_text(content)
    path.chmod(0o755)


def make_fake_docker(tmp_path):
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir(exist_ok=True)
    write_executable(bin_dir / "docker", FAKE_DOCKER)
    return bin_dir


def base_env(tmp_path, bin_dir, state=None):
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("MOEKEY_", "FAKE_DOCKER_"))
    }
    env.update(
        {
            "PATH": f"{bin_dir}:{env.get('PATH', '')}",
            "HOME": str(tmp_path / "home"),
            "FAKE_DOCKER_LOG": str(tmp_path / "docker.log"),
            "FAKE_DOCKER_STATE": str(tmp_path / "docker-state.json"),
        }
    )
    (tmp_path / "docker-state.json").write_text(json.dumps(state or {}))
    return env


def install_env(tmp_path, provider="safebooru", **overrides):
    env = {
        "MOEKEY_HOME": str(tmp_path / "moekey-home"),
        "MOEKEY_INSTANCE_URL": "https://misskey.test",
        "MOEKEY_TOKEN": "token-with-'quote",
        "MOEKEY_PROVIDER": provider,
        "MOEKEY_SEARCH_TAGS": "cat, blue_sky",
    }
    if provider == "gelbooru":
        env["MOEKEY_GELBOORU_API_KEY"] = "gel-key"
        env["MOEKEY_GELBOORU_USER_ID"] = "12345"
    elif provider == "danbooru":
        env["MOEKEY_DANBOORU_USERNAME"] = "alice"
        env["MOEKEY_DANBOORU_API_KEY"] = "dan-key"
    env.update(overrides)
    return env


def run_moekey(tmp_path, *args, env=None, state=None):
    bin_dir = make_fake_docker(tmp_path)
    run_env = base_env(tmp_path, bin_dir, state=state)
    if env:
        run_env.update(env)
    return subprocess.run(
        ["bash", str(MOEKEY), *args],
        env=run_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def docker_calls(tmp_path):
    log = tmp_path / "docker.log"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines() if line]


class PtySession:
    def __init__(self, args, env):
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.execvpe(args[0], args, env)
        self.buffer = b""
        self.pos = 0

    def _read_available(self, timeout):
        ready, _, _ = select.select([self.fd], [], [], timeout)
        if not ready:
            return
        try:
            data = os.read(self.fd, 4096)
        except OSError:
            return
        if data:
            self.buffer += data

    def expect(self, marker, timeout=10):
        target = marker.encode()
        deadline = time.time() + timeout
        while time.time() < deadline:
            index = self.buffer.find(target, self.pos)
            if index != -1:
                chunk = self.buffer[self.pos : index + len(target)]
                self.pos = index + len(target)
                return chunk.decode("utf-8", "replace")
            self._read_available(0.1)
        transcript = self.buffer[self.pos :].decode("utf-8", "replace")
        raise AssertionError(
            f"Timed out waiting for {marker!r}; remaining output:\n{transcript}"
        )

    def send(self, text):
        os.write(self.fd, text.encode())

    def send_line(self, text=""):
        self.send(text + "\n")

    def wait(self, timeout=20):
        deadline = time.time() + timeout
        while time.time() < deadline:
            self._read_available(0.05)
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                self._read_available(0.05)
                return os.waitstatus_to_exitcode(status)
        raise AssertionError(
            "Timed out waiting for process to exit; output:\n"
            + self.buffer[self.pos :].decode("utf-8", "replace")
        )

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass


def spawn_moekey(tmp_path, *args, env=None):
    bin_dir = make_fake_docker(tmp_path)
    run_env = base_env(tmp_path, bin_dir, state={})
    if env:
        run_env.update(env)
    return PtySession(["bash", str(MOEKEY), *args], run_env)


def test_shell_scripts_parse():
    for script in (MOEKEY, INSTALLER):
        result = subprocess.run(
            ["bash", "-n", str(script)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr


def test_bootstrap_installs_manager_and_forwards_args(tmp_path):
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    fake_curl_path = bin_dir / "curl"
    fake_curl_path.write_text(
        "#!/usr/bin/env python3\n"
        "import shutil, sys\n"
        "out = sys.argv[sys.argv.index('-o') + 1]\n"
        f"shutil.copyfile({str(MOEKEY)!r}, out)\n"
    )
    fake_curl_path.chmod(0o755)
    target_bin = tmp_path / "local-bin"
    env = base_env(tmp_path, bin_dir)
    env.update({"MOEKEY_BIN_DIR": str(target_bin)})
    result = subprocess.run(
        ["bash", str(INSTALLER), "--help"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    installed = target_bin / "moekey"
    assert installed.is_file()
    assert os.access(installed, os.X_OK)
    assert "Usage: moekey" in result.stdout
    assert not (tmp_path / "home" / ".bashrc").exists()


def test_bootstrap_adds_path_when_requested_and_is_idempotent(tmp_path):
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    fake_curl_path = bin_dir / "curl"
    fake_curl_path.write_text(
        "#!/usr/bin/env python3\n"
        "import shutil, sys\n"
        "out = sys.argv[sys.argv.index('-o') + 1]\n"
        f"shutil.copyfile({str(MOEKEY)!r}, out)\n"
    )
    fake_curl_path.chmod(0o755)
    target_bin = tmp_path / "local bin's dir"
    env = base_env(tmp_path, bin_dir)
    env.update(
        {
            "MOEKEY_BIN_DIR": str(target_bin),
            "MOEKEY_ADD_TO_PATH": "1",
            "SHELL": "/bin/bash",
        }
    )
    for _ in range(2):
        result = subprocess.run(
            ["bash", str(INSTALLER), "--help"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr

    bashrc = tmp_path / "home" / ".bashrc"
    content = bashrc.read_text()
    assert content.count("# >>> MoeKey PATH >>>") == 1
    assert "export PATH=" in content
    assert "local bin" in content
    check = subprocess.run(
        ["bash", "-n", str(bashrc)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert check.returncode == 0, check.stderr


def test_bootstrap_configures_fish_even_when_bin_is_already_in_process_path(tmp_path):
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    fake_curl_path = bin_dir / "curl"
    fake_curl_path.write_text(
        "#!/usr/bin/env python3\n"
        "import shutil, sys\n"
        "out = sys.argv[sys.argv.index('-o') + 1]\n"
        f"shutil.copyfile({str(MOEKEY)!r}, out)\n"
    )
    fake_curl_path.chmod(0o755)
    target_bin = tmp_path / "local-bin"
    xdg_config = tmp_path / "xdg-config"
    env = base_env(tmp_path, bin_dir)
    env.update(
        {
            "MOEKEY_BIN_DIR": str(target_bin),
            "MOEKEY_ADD_TO_PATH": "1",
            "SHELL": "/bin/fish",
            "XDG_CONFIG_HOME": str(xdg_config),
        }
    )
    # Simulate running from a process whose inherited PATH already contains
    # the install directory, while the persistent fish config does not.
    env["PATH"] = f"{target_bin}:{env['PATH']}"
    result = subprocess.run(
        ["bash", str(INSTALLER), "--help"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    fish_file = xdg_config / "fish" / "conf.d" / "moekey-path.fish"
    assert fish_file.is_file()
    content = fish_file.read_text()
    assert content.count("# >>> MoeKey PATH >>>") == 1
    assert f"fish_add_path '{target_bin}'" in content
    assert "exec fish" in result.stdout

    again = subprocess.run(
        ["bash", str(INSTALLER), "--help"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert again.returncode == 0, again.stderr
    assert fish_file.read_text().count("# >>> MoeKey PATH >>>") == 1

    if shutil.which("fish"):
        fish_env = {
            "HOME": str(tmp_path / "home"),
            "XDG_CONFIG_HOME": str(xdg_config),
            "PATH": "/usr/bin:/bin",
        }
        lookup = subprocess.run(
            ["fish", "-c", "command -v moekey"],
            env=fish_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert lookup.returncode == 0, lookup.stderr
        assert Path(lookup.stdout.strip()) == target_bin / "moekey"


def test_bootstrap_does_not_edit_path_when_declined(tmp_path):
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    fake_curl_path = bin_dir / "curl"
    fake_curl_path.write_text(
        "#!/usr/bin/env python3\n"
        "import shutil, sys\n"
        "out = sys.argv[sys.argv.index('-o') + 1]\n"
        f"shutil.copyfile({str(MOEKEY)!r}, out)\n"
    )
    fake_curl_path.chmod(0o755)
    target_bin = tmp_path / "local-bin"
    bashrc = tmp_path / "home" / ".bashrc"
    bashrc.parent.mkdir(parents=True)
    bashrc.write_text("# existing\n")
    env = base_env(tmp_path, bin_dir)
    env.update(
        {
            "MOEKEY_BIN_DIR": str(target_bin),
            "MOEKEY_ADD_TO_PATH": "0",
            "SHELL": "/bin/bash",
        }
    )
    result = subprocess.run(
        ["bash", str(INSTALLER), "--help"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert bashrc.read_text() == "# existing\n"


def test_noninteractive_install_creates_private_config_and_starts(tmp_path):
    env = install_env(tmp_path)
    result = run_moekey(tmp_path, "install", env=env)
    assert result.returncode == 0, result.stderr
    assert "token-with-'quote" not in result.stdout
    assert "token-with-'quote" not in result.stderr

    instance_dir = tmp_path / "moekey-home" / "default"
    config_file = instance_dir / "config" / "settings.yml"
    compose_file = instance_dir / "docker-compose.yml"
    data_dir = instance_dir / "data"
    assert config_file.is_file()
    assert compose_file.is_file()
    assert data_dir.is_dir()
    assert stat.S_IMODE(config_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(compose_file.stat().st_mode) == 0o600
    assert stat.S_IMODE((instance_dir / "config").stat().st_mode) == 0o700
    assert stat.S_IMODE(data_dir.stat().st_mode) == 0o700

    loaded = bot.load_config(config_file)
    bot.validate_config(loaded)
    assert loaded["misskey"]["token"] == "token-with-'quote"
    assert loaded["booru"]["searches"][0]["tags"] == ["cat", "blue_sky"]

    compose = compose_file.read_text()
    assert 'com.moekey.managed: "true"' in compose
    assert "com.moekey.instance: 'default'" in compose
    assert "./config:/config:ro" in compose

    calls = docker_calls(tmp_path)
    assert any(call[:2] == ["compose", "version"] for call in calls)
    assert any(call[0] == "pull" for call in calls)
    runs = [call for call in calls if call[0] == "run"]
    assert len(runs) == 1
    assert "python" in runs[0] and "bot.py" in runs[0] and "--check" in runs[0]
    assert (
        str(tmp_path / "moekey-home" / "default" / "config") + ":/config:ro" in runs[0]
    )
    assert any("up" in call and "-d" in call for call in calls if call[0] == "compose")
    flat_calls = "\n".join(" ".join(call) for call in calls)
    assert "token-with-'quote" not in flat_calls


def test_install_normalizes_bare_instance_domain(tmp_path):
    env = install_env(tmp_path, MOEKEY_INSTANCE_URL="misskey.test/")
    result = run_moekey(tmp_path, "install", env=env)
    assert result.returncode == 0, result.stderr
    config_file = tmp_path / "moekey-home" / "default" / "config" / "settings.yml"
    loaded = bot.load_config(config_file)
    bot.validate_config(loaded)
    assert loaded["misskey"]["instance_url"] == "https://misskey.test"


def test_installer_rejects_invalid_instance_domain(tmp_path):
    env = install_env(tmp_path, MOEKEY_INSTANCE_URL="ftp://invalid.example")
    result = run_moekey(tmp_path, "install", env=env)
    assert result.returncode != 0
    assert "MOEKEY_INSTANCE_URL" in result.stderr
    assert not (tmp_path / "moekey-home" / "default").exists()


def test_install_preserves_existing_instance_directory(tmp_path):
    instance_dir = tmp_path / "moekey-home" / "default"
    config_file = instance_dir / "config" / "settings.yml"
    config_file.parent.mkdir(parents=True)
    config_file.write_text("sentinel: keep-me\n")
    before = config_file.read_bytes()

    result = run_moekey(tmp_path, "install", env=install_env(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "Nothing will be overwritten" in result.stdout
    assert config_file.read_bytes() == before
    assert not (instance_dir / "docker-compose.yml").exists()
    calls = "\n".join(" ".join(call) for call in docker_calls(tmp_path))
    assert "pull" not in calls
    assert " up " not in calls


def test_install_detects_unmanaged_container_without_touching_it(tmp_path):
    old_repo = tmp_path / "old-repo"
    old_repo.mkdir()
    old_settings = old_repo / "settings.yml"
    old_settings.write_text("existing: true\n")
    inspect = (
        "/misskey-booru-bot|running|misskey-booru-bot:latest|"
        f"<no value>|<no value>|<no value>|misskey-booru-bot|{old_repo}"
    )
    state = {"ps_ids": ["abc123"], "inspect": {"abc123": inspect}}
    result = run_moekey(tmp_path, "install", env=install_env(tmp_path), state=state)
    assert result.returncode == 0, result.stderr
    assert "misskey-booru-bot" in result.stdout
    assert "Nothing will be overwritten" in result.stdout
    assert old_settings.read_text() == "existing: true\n"
    assert not (tmp_path / "moekey-home").exists()
    calls = docker_calls(tmp_path)
    assert not any(call[0] in {"pull", "run"} for call in calls)
    assert not any(call[:2] == ["compose", "-f"] and "up" in call for call in calls)


def test_named_install_leaves_existing_bot_untouched(tmp_path):
    existing_dir = tmp_path / "moekey-home" / "default"
    existing_config = existing_dir / "config" / "settings.yml"
    existing_config.parent.mkdir(parents=True)
    existing_config.write_text("sentinel: default\n")

    result = run_moekey(
        tmp_path,
        "install",
        "--name",
        "second",
        env=install_env(tmp_path, provider="danbooru"),
    )
    assert result.returncode == 0, result.stderr
    assert existing_config.read_text() == "sentinel: default\n"
    second_dir = tmp_path / "moekey-home" / "second"
    assert (second_dir / "config" / "settings.yml").is_file()
    loaded = bot.load_config(second_dir / "config" / "settings.yml")
    bot.validate_config(loaded)
    assert loaded["booru"]["provider"] == "danbooru"
    calls = docker_calls(tmp_path)
    assert any(call[0] == "pull" for call in calls)
    assert any(call[0] == "compose" and "up" in call for call in calls)


def test_install_cleans_new_directory_when_validation_fails(tmp_path):
    result = run_moekey(
        tmp_path,
        "install",
        env=install_env(tmp_path),
        state={"fail_run": True},
    )
    assert result.returncode != 0
    assert not (tmp_path / "moekey-home" / "default").exists()
    calls = docker_calls(tmp_path)
    assert not any(call[0] == "compose" and "up" in call for call in calls)


def test_install_pull_failure_leaves_no_files_when_build_also_fails(tmp_path):
    env = install_env(tmp_path, MOEKEY_SOURCE_DIR=str(REPO))
    result = run_moekey(
        tmp_path,
        "install",
        env=env,
        state={"fail_pull": True, "fail_build": True},
    )
    assert result.returncode != 0
    assert not (tmp_path / "moekey-home" / "default").exists()
    assert "local source build failed" in result.stderr


def test_install_falls_back_to_local_source_build_when_pull_denied(tmp_path):
    env = install_env(
        tmp_path,
        MOEKEY_SOURCE_DIR=str(REPO),
        MOEKEY_REF="main",
    )
    result = run_moekey(
        tmp_path,
        "install",
        env=env,
        state={"fail_pull": True},
    )
    assert result.returncode == 0, result.stderr
    instance_dir = tmp_path / "moekey-home" / "default"
    assert (instance_dir / "image").read_text().strip() == "moekey-local:default"
    assert (instance_dir / "source_ref").read_text().strip() == "main"
    assert (
        "image: 'moekey-local:default'"
        in (instance_dir / "docker-compose.yml").read_text()
    )
    calls = docker_calls(tmp_path)
    assert any(call[0] == "pull" for call in calls)
    builds = [call for call in calls if call[0] == "build"]
    assert len(builds) == 1
    assert builds[0][:3] == ["build", "-t", "moekey-local:default"]
    assert any(call[0] == "compose" and "up" in call for call in calls)


def test_managed_local_build_update_rebuilds_without_pull(tmp_path):
    state, instance_dir, config_file = managed_state(tmp_path)
    (instance_dir / "image").write_text("moekey-local:default\n")
    (instance_dir / "source_ref").write_text("v0.1.0\n")
    before = config_file.read_bytes()
    result = run_moekey(
        tmp_path,
        "update",
        env={"MOEKEY_SOURCE_DIR": str(REPO)},
        state=state,
    )
    assert result.returncode == 0, result.stderr
    assert config_file.read_bytes() == before
    calls = docker_calls(tmp_path)
    assert not any(call[0] == "pull" for call in calls)
    builds = [call for call in calls if call[0] == "build"]
    assert len(builds) == 1
    assert builds[0][:3] == ["build", "-t", "moekey-local:default"]
    assert any(call[0] == "compose" and "up" in call for call in calls)


def test_list_and_lifecycle_commands_for_existing_container(tmp_path):
    old_repo = tmp_path / "old-repo"
    old_repo.mkdir()
    (old_repo / "settings.yml").write_text("existing: true\n")
    inspect = (
        "/misskey-booru-bot|running|misskey-booru-bot:latest|"
        f"<no value>|<no value>|<no value>|misskey-booru-bot|{old_repo}"
    )
    state = {
        "ps_ids": ["abc123"],
        "inspect": {"abc123": inspect},
        "status_output": "State: running\nHealth: healthy\nImage: misskey-booru-bot:latest\nStarted: now",
    }
    listed = run_moekey(tmp_path, "list", state=state)
    assert listed.returncode == 0, listed.stderr
    assert "misskey-booru-bot" in listed.stdout
    assert "unmanaged" in listed.stdout
    assert str(old_repo / "settings.yml") in listed.stdout

    status = run_moekey(tmp_path, "status", state=state)
    assert status.returncode == 0, status.stderr
    assert "State: running" in status.stdout
    assert "Health: healthy" in status.stdout

    restarted = run_moekey(tmp_path, "restart", state=state)
    assert restarted.returncode == 0, restarted.stderr
    stopped = run_moekey(tmp_path, "stop", state=state)
    assert stopped.returncode == 0, stopped.stderr
    started = run_moekey(tmp_path, "start", state=state)
    assert started.returncode == 0, started.stderr
    logs = run_moekey(tmp_path, "logs", "-f", state=state)
    assert logs.returncode == 0, logs.stderr

    calls = docker_calls(tmp_path)
    assert ["restart", "abc123"] in calls
    assert ["stop", "abc123"] in calls
    assert ["start", "abc123"] in calls
    assert ["logs", "--tail", "200", "-f", "abc123"] in calls
    assert not any("down" in call or "rm" in call for call in calls)
    assert (old_repo / "settings.yml").read_text() == "existing: true\n"


def test_unmanaged_update_is_refused_without_pull(tmp_path):
    old_repo = tmp_path / "old-repo"
    old_repo.mkdir()
    settings = old_repo / "settings.yml"
    settings.write_text("existing: true\n")
    inspect = (
        "/misskey-booru-bot|running|misskey-booru-bot:latest|"
        f"<no value>|<no value>|<no value>|misskey-booru-bot|{old_repo}"
    )
    state = {"ps_ids": ["abc123"], "inspect": {"abc123": inspect}}
    result = run_moekey(tmp_path, "update", state=state)
    assert result.returncode != 0
    assert "not managed by this installer" in result.stderr
    calls = docker_calls(tmp_path)
    assert not any(call[0] == "pull" for call in calls)
    assert settings.read_text() == "existing: true\n"


def managed_state(tmp_path):
    instance_dir = tmp_path / "moekey-home" / "default"
    config_dir = instance_dir / "config"
    config_dir.mkdir(parents=True)
    config_file = config_dir / "settings.yml"
    config_file.write_text(
        "misskey:\n"
        "  instance_url: 'https://misskey.test'\n"
        "  token: 'test-token-12345'\n"
        "booru:\n"
        "  provider: 'safebooru'\n"
        "  searches:\n"
        "    - name: default\n"
        "      tags:\n"
        "        - 'cat'\n"
    )
    (instance_dir / "docker-compose.yml").write_text("services: {}\n")
    (instance_dir / "image").write_text("ghcr.io/nihil-vt/moekey:latest\n")
    inspect = (
        "/moekey-default|running|ghcr.io/nihil-vt/moekey:latest|"
        f"true|default|{instance_dir}|<no value>|<no value>"
    )
    return (
        {
            "ps_ids": ["def456"],
            "inspect": {"def456": inspect},
            "status_output": "State: running\nHealth: healthy\nImage: ghcr.io/nihil-vt/moekey:latest\nStarted: now",
        },
        instance_dir,
        config_file,
    )


def test_managed_update_validates_before_recreating_and_preserves_files(tmp_path):
    state, instance_dir, config_file = managed_state(tmp_path)
    before = config_file.read_bytes()
    result = run_moekey(tmp_path, "update", state=state)
    assert result.returncode == 0, result.stderr
    assert config_file.read_bytes() == before
    calls = docker_calls(tmp_path)
    pull_index = next(i for i, call in enumerate(calls) if call[0] == "pull")
    run_index = next(i for i, call in enumerate(calls) if call[0] == "run")
    up_index = next(
        i for i, call in enumerate(calls) if call[0] == "compose" and "up" in call
    )
    assert pull_index < run_index < up_index
    run_call = calls[run_index]
    assert str(instance_dir / "config") + ":/config:ro" in run_call
    assert "--check" in run_call


def test_managed_update_stops_before_recreate_when_validation_fails(tmp_path):
    state, _instance_dir, config_file = managed_state(tmp_path)
    state["fail_run"] = True
    before = config_file.read_bytes()
    result = run_moekey(tmp_path, "update", state=state)
    assert result.returncode != 0
    assert "existing bot was not changed" in result.stderr
    assert config_file.read_bytes() == before
    calls = docker_calls(tmp_path)
    assert any(call[0] == "pull" for call in calls)
    assert any(call[0] == "run" for call in calls)
    assert not any(call[0] == "compose" and "up" in call for call in calls)


def test_interactive_wizard_masks_edits_and_confirms(tmp_path):
    env = {"MOEKEY_HOME": str(tmp_path / "moekey-home")}
    session = spawn_moekey(tmp_path, "install", env=env)
    try:
        session.expect("Misskey domain or URL")
        session.send_line("ftp://not-http.example")
        session.expect("Enter a valid domain or http(s) URL.")
        session.expect("Misskey domain or URL")
        session.send_line("misskey.test/")
        session.expect("Misskey bot API token:")
        # Type an extra character, erase it with Backspace, then Enter.
        session.send("MyTok_123x\x7f\n")
        chunk = session.expect("Booru provider")
        assert "MyTok_123x" not in chunk
        assert "*********" in chunk

        session.send_line("invalid")
        session.expect("Provider must be gelbooru, danbooru, or safebooru.")
        session.expect("Booru provider")
        session.send_line("danbooru")
        session.expect("Danbooru username")
        session.send_line("alice")
        session.expect("Danbooru API key")
        session.send("APIKey_456x\x7f\n")
        chunk = session.expect("Search tags")
        assert "APIKey_456x" not in chunk
        assert "*********" in chunk
        session.send_line("oshino_shinobu")

        review = session.expect("Choice:")
        assert "Review MoeKey configuration" in review
        assert "https://misskey.test" in review
        assert "MyTok_123" not in review
        assert "APIKey_456" not in review
        assert "*********" in review
        assert "oshino_shinobu" in review

        session.send_line("s")
        revealed = session.expect("Choice:")
        assert "MyTok_123" in revealed
        assert "APIKey_456" in revealed

        session.send_line("s")
        hidden = session.expect("Choice:")
        assert "MyTok_123" not in hidden
        assert "APIKey_456" not in hidden

        session.send_line("2")
        session.expect("Misskey bot API token:")
        session.send_line("NewTok_789")
        review = session.expect("Choice:")
        assert "NewTok_789" not in review

        session.send_line("5")
        session.expect("Search tags")
        session.send_line("cat, dog")
        review = session.expect("Choice:")
        assert "cat dog" in review
        session.send_line("y")
        code = session.wait()
        assert code == 0
    finally:
        session.close()

    config_file = tmp_path / "moekey-home" / "default" / "config" / "settings.yml"
    loaded = bot.load_config(config_file)
    bot.validate_config(loaded)
    assert loaded["misskey"]["instance_url"] == "https://misskey.test"
    assert loaded["misskey"]["token"] == "NewTok_789"
    assert loaded["booru"]["provider"] == "danbooru"
    assert loaded["booru"]["danbooru"]["username"] == "alice"
    assert loaded["booru"]["danbooru"]["api_key"] == "APIKey_456"
    assert loaded["booru"]["searches"][0]["tags"] == ["cat", "dog"]


def test_interactive_review_cancel_writes_nothing(tmp_path):
    env = {
        "MOEKEY_HOME": str(tmp_path / "moekey-home"),
        "MOEKEY_INSTANCE_URL": "https://misskey.test",
        "MOEKEY_TOKEN": "CancelToken_123",
        "MOEKEY_PROVIDER": "safebooru",
        "MOEKEY_SEARCH_TAGS": "cat",
    }
    session = spawn_moekey(tmp_path, "install", env=env)
    try:
        review = session.expect("Choice:")
        assert "CancelToken_123" not in review
        assert "*********" in review
        session.send_line("q")
        code = session.wait()
        assert code == 0
        output = session.buffer.decode("utf-8", "replace")
        assert "Installation cancelled. No files were changed." in output
    finally:
        session.close()
    assert not (tmp_path / "moekey-home" / "default").exists()
    calls = docker_calls(tmp_path)
    assert not any(call[0] in {"pull", "run"} for call in calls)
    assert not any(call[0] == "compose" and "up" in call for call in calls)


def test_multiple_bots_require_explicit_name(tmp_path):
    old_repo = tmp_path / "old-repo"
    old_repo.mkdir()
    (old_repo / "settings.yml").write_text("existing: true\n")
    unmanaged = (
        "/misskey-booru-bot|running|misskey-booru-bot:latest|"
        f"<no value>|<no value>|<no value>|misskey-booru-bot|{old_repo}"
    )
    state, _instance_dir, _config = managed_state(tmp_path)
    state["ps_ids"] = ["abc123", "def456"]
    state["inspect"]["abc123"] = unmanaged

    ambiguous = run_moekey(tmp_path, "status", state=state)
    assert ambiguous.returncode != 0
    assert "Multiple MoeKey bots" in ambiguous.stderr

    selected = run_moekey(tmp_path, "status", "misskey-booru-bot", state=state)
    assert selected.returncode == 0, selected.stderr
    assert "Container: misskey-booru-bot" in selected.stdout
