#!/usr/bin/env python3
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time
import uuid


def scheduler():
    if sys.platform == 'darwin':
        return 'launchd'
    if sys.platform.startswith('linux') and shutil.which('systemd-run') and shutil.which('systemctl'):
        return 'systemd'
    raise RuntimeError('Codex background waits require launchd on macOS or a Linux systemd user manager')


def submit_job(state, path, codex):
    environment = {'PATH': os.environ['PATH'], 'CODEX_THREAD_ID': state['thread']}
    for key in ('CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'WAIT_FOR_STATE_DIR', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME'):
        if key in os.environ:
            environment[key] = os.environ[key]
    command = ['/usr/bin/env', *[f'{key}={value}' for key, value in environment.items()],
               sys.executable, str(Path(__file__).resolve()), 'run', str(path), codex]
    label = state['launch_label']
    if state['scheduler'] == 'launchd':
        args = ['/bin/launchctl', 'submit', '-l', label, '--']
    else:
        args = ['systemd-run', '--user', '--quiet', '--collect', '--unit', label, '--']
    result = subprocess.run([*args, *command], capture_output=True, timeout=15)
    if result.returncode:
        raise RuntimeError(f'{state["scheduler"]} registration exited {result.returncode}')


def remove_job(state):
    label = state['launch_label']
    if state.get('scheduler', 'launchd') == 'launchd':
        result = subprocess.run(['/bin/launchctl', 'remove', label], capture_output=True, timeout=15)
        return result.returncode in (0, 3)
    result = subprocess.run(['systemctl', '--user', 'stop', label], capture_output=True, timeout=15)
    return result.returncode in (0, 5)


def save(path, state):
    if not path.exists():
        raise FileNotFoundError(path)
    state['updated'] = int(time.time())
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1) + '\n')
    tmp.replace(path)


def start(path, thread, identifier, what, every, duration, check):
    codex = shutil.which('codex')
    if codex is None:
        raise RuntimeError('codex CLI not found')
    codex = str(Path(codex).resolve())
    help_result = subprocess.run([codex, 'queue', '--help'], capture_output=True, timeout=15)
    if help_result.returncode or b'--resume' not in help_result.stdout:
        raise RuntimeError('update Codex to a version with codex queue --resume')
    backend = scheduler()
    now = int(time.time())
    label = 'wait-for-codex-' + uuid.uuid4().hex
    state = dict(id=identifier, what=what, cmd=check, every=int(every), started=now,
                 deadline=now + int(duration), pid=0, status='starting', polls=0, last_exit=-1,
                 codex_background=1, launch_label=label, delivery='pending',
                 scheduler=backend, thread=thread, cwd=os.getcwd(), updated=now)
    with path.open('x') as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    try:
        submit_job(state, path, codex)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        try:
            remove_job(state)
        except (OSError, subprocess.SubprocessError):
            pass
        path.unlink(missing_ok=True)
        raise
    print(f'wait-for[{identifier}]: {backend} background job {label}, polling every {every}s '
          f'until {time.strftime("%Y-%m-%d %H:%M", time.localtime(state["deadline"]))}; '
          'delivery: codex queue --resume to this thread')


def probe(state):
    remaining = max(0.1, state['deadline'] - time.time())
    try:
        result = subprocess.run(['/bin/bash', '-c', state['cmd']], cwd=state['cwd'],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, errors='replace', timeout=remaining)
        lines = result.stdout.splitlines()
        return result.returncode, lines[-1][:1024] if lines else ''
    except subprocess.TimeoutExpired:
        return 124, 'probe exceeded wait deadline'
    except OSError as error:
        return 126, f'probe failed ({type(error).__name__})'


def deliver(path, state, codex):
    identifier = state['id']
    helper = shlex.quote(str(Path(__file__).with_name('wait-for.sh').resolve()))
    state_root = shlex.quote(str(path.parent.parent))
    thread = shlex.quote(state['thread'])
    helper_command = f'WAIT_FOR_STATE_DIR={state_root} WAIT_FOR_SESSION={thread} {helper}'
    message = (f'wait-for[{identifier}]: {state["status"]}. '
               f'Run {helper_command} result {identifier} to read the recorded probe result. '
               'Continue the original task or report the timeout, then acknowledge this wait with '
               f'{helper_command} ack {identifier}.')
    try:
        for attempt in range(3):
            if not path.exists():
                return
            result = subprocess.run([codex, 'queue', '--thread', state['thread'], '--resume',
                                     '--message', message], capture_output=True, timeout=45,
                                    cwd=state['cwd'] if Path(state['cwd']).is_dir() else str(Path.home()))
            if result.returncode == 0:
                state['delivery'] = 'queued_with_warning' if result.stderr.strip() else 'queued'
                break
            if attempt < 2:
                time.sleep(15)
        else:
            state['delivery'] = 'failed'
            state['delivery_error'] = f'codex queue exited {result.returncode}'
    except (OSError, subprocess.SubprocessError) as error:
        state['delivery'] = 'failed'
        state['delivery_error'] = type(error).__name__
    save(path, state)


def run(path, codex):
    state = json.loads(path.read_text())
    try:
        state.update(pid=os.getpid(), status='waiting')
        save(path, state)
        while path.exists():
            if time.time() >= state['deadline']:
                state['status'] = 'timeout'
                break
            rc, output = probe(state)
            state.update(polls=state['polls'] + 1, last_exit=rc, last_result=output,
                         last_check=int(time.time()))
            if rc == 0:
                state['status'] = 'done'
                break
            save(path, state)
            time.sleep(max(0, min(state['every'], state['deadline'] - time.time())))
        if path.exists():
            save(path, state)
            deliver(path, state, codex)
    finally:
        if state.get('scheduler', 'launchd') == 'launchd':
            remove_job(state)


def control(path, action):
    state = json.loads(path.read_text())
    if action == 'ack' and state['status'] not in ('done', 'timeout'):
        raise RuntimeError('wait is still running; use cancel to stop it')
    if not remove_job(state):
        raise RuntimeError('could not remove the background job')
    path.unlink(missing_ok=True)
    print(f'wait-for[{state["id"]}]: ' + ('acknowledged' if action == 'ack' else 'cancelled'))


if __name__ == '__main__':
    os.umask(0o077)
    try:
        action, file, *args = sys.argv[1:]
        path = Path(file).resolve()
        if action == 'start':
            start(path, *args)
        elif action == 'run':
            run(path, *args)
        elif action in ('ack', 'cancel'):
            control(path, action)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f'wait-for: {error}', file=sys.stderr)
        sys.exit(1)
