#!/usr/bin/env python3
import hashlib, json, os, pathlib, shutil, socket, subprocess, sys, tarfile, tempfile, time, yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
ARTIFACT = pathlib.Path(os.environ.get('ZABBIX_AUDIT_DIR', 'tests/artifacts')) / 'community-zabbix-4.3.0.tar.gz'
PROTECTED_SHA256 = {
    'tasks/main.yml': '15be66db3da9d94d91278d3fa9096310df0b0089acb37409042ac58f7fc326b2',
    'tasks/include-file.yml': '37c6a2445cc7b3d164b6c848b9d7b249b01387a41711c21377cf60acedc143f4',
}

def require(value, message):
    if not value: raise AssertionError(message)
def text(path): return (ROOT / path).read_text()
def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0)); return s.getsockname()[1]
def requests(log):
    if not log.exists(): return []
    return [json.loads(x) for x in log.read_text().splitlines() if x]
def methods(log): return [json.loads(x['body'])['method'] for x in requests(log)]
def start_api(port, state, log, capture=False):
    cmd=[sys.executable,str(ROOT/'tests/fake_zabbix_api.py'),'--port',str(port),'--state',str(state),'--log',str(log)]
    if capture: cmd.append('--proxy-capture')
    p=subprocess.Popen(cmd,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,text=True)
    for _ in range(50):
        with socket.socket() as s:
            if s.connect_ex(('127.0.0.1',port)) == 0: return p
        time.sleep(.05)
    raise AssertionError(p.stderr.read())

def listener_contract_harness():
    valid=('LISTEN 0 4096 192.0.2.20:10050 0.0.0.0:* '
           'users:(("zabbix_agent2",pid=1,fd=7))')
    invalid=(
        ['LISTEN 0 4096 0.0.0.0:9999 0.0.0.0:* users:(("zabbix_agent2",pid=1,fd=8))'],
        ['LISTEN 0 4096 [::]:9999 [::]:* users:(("zabbix_agent2",pid=1,fd=8))'],
        ['LISTEN 0 4096 1192.0.2.20:10050 0.0.0.0:* users:(("zabbix_agent2",pid=1,fd=7))'],
        ['LISTEN 0 4096 192.0.2.20:10051 0.0.0.0:* users:(("zabbix_agent2",pid=1,fd=7))'],
        ['LISTEN 0 4096 192.0.2.20:10050 0.0.0.0:* users:(("other",pid=1,fd=7))'],
        [valid,'LISTEN 0 4096 0.0.0.0:9999 0.0.0.0:* users:(("zabbix_agent2",pid=1,fd=8))'],
        [valid,valid.replace('pid=1','pid=2')],
    )
    assertions="""          - >-
            fixture |
            select('search', '\"zabbix_agent2\"') |
            select('match', '^LISTEN\\s+\\d+\\s+\\d+\\s+' ~
            (management_ip | regex_escape) ~ ':10050\\s+\\S+\\s+users:') |
            list | length == 1
          - >-
            fixture |
            select('search', '\"zabbix_agent2\"') | list | length == 1
"""
    with tempfile.TemporaryDirectory() as td:
        d=pathlib.Path(td); config=d/'ansible.cfg'
        config.write_text('[defaults]\nretry_files_enabled=False\n')
        env=os.environ.copy(); env['ANSIBLE_CONFIG']=str(config)
        cases=[('valid',[valid],True)]+[(f'invalid-{i}',v,False) for i,v in enumerate(invalid)]
        for name,fixture,expected in cases:
            play=d/f'{name}.yml'
            play.write_text('---\n- hosts: localhost\n  connection: local\n  gather_facts: false\n'
                            f'  vars:\n    management_ip: 192.0.2.20\n    fixture: {json.dumps(fixture)}\n'
                            '  tasks:\n    - ansible.builtin.assert:\n        that:\n'+assertions)
            result=subprocess.run(['ansible-playbook',str(play),'-i','localhost,'],cwd=d,env=env,
                                  text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
            require((result.returncode==0)==expected,f'{name} listener result:\n{result.stdout}')

def rpm_audit_contract_harness(install9_tasks):
    """Execute production audit/cleanup tasks with controlled RPM commands."""
    staging = next(task for task in install9_tasks
                   if task.get('name') == 'Stage, audit, and install exact EL9 Zabbix RPMs')
    audit = next(task for task in staging['block']
                 if task.get('name') == 'Verify cryptographic RPM signatures, exact EVRs, and RSA header key')
    cleanup = staging['always'][0]
    cleanup_assert = next(task for task in install9_tasks
                          if task.get('name') == 'Require successful audited RPM staging cleanup')
    with tempfile.TemporaryDirectory() as td:
        d=pathlib.Path(td); bindir=d/'bin'; bindir.mkdir()
        (d/'ansible.cfg').write_text('[defaults]\nretry_files_enabled=False\n')
        # The exact production shell task is retained. These fakes control only
        # its external command boundary and record unconditional cleanup.
        (bindir/'rpmkeys').write_text('''#!/bin/sh
[ "$1" = --checksig ] && [ "$#" -eq 2 ] || {
  printf 'unexpected rpmkeys arguments: %s\\n' "$*" >&2
  exit 64
}
[ "$RPM_CASE" = corrupt ] && exit 1
printf '%s: digests signatures OK\\n' "$2"
''')
        (bindir/'rpm').write_text('''#!/bin/sh
if [ "$1" = -Kv ]; then
  [ "$RPM_CASE" = corrupt ] && exit 1
  key=b5333005; [ "$RPM_CASE" = wrong-key ] && key=deadbeef
  printf '%s: Header V4 RSA/SHA512 Signature, key ID %s: OK\\n' "$2" "$key"
else
  key=b5333005; [ "$RPM_CASE" = wrong-key ] && key=deadbeef
  printf '2:8.0.0-release1.el9|RSA/SHA512, Key ID %s\\n' "$key"
fi
''')
        (bindir/'rm').write_text('#!/bin/sh\nprintf cleaned > "$CLEANUP_MARKER"\n[ "$RPM_CASE" = cleanup-fail ] && exit 23\nexit 0\n')
        for p in bindir.iterdir(): p.chmod(0o755)
        for case, expected_ok, primary in (('ok',True,None), ('corrupt',False,'RPM signature audit failed'),
                                           ('wrong-key',False,'RPM signature audit failed'),
                                           ('cleanup-fail',False,'cleanup failed')):
            stage=d/f'stage-{case}'; stage.mkdir(); marker=d/f'cleanup-{case}'
            audit_copy=dict(audit); audit_copy.pop('become', None)
            cleanup_copy=dict(cleanup); cleanup_copy.pop('become', None)
            tasks=[{'ansible.builtin.set_fact': {'_zabbix_onboarding_rpm_stage': {'path': str(stage)}}},
                   {'block':[audit_copy], 'always':[cleanup_copy]}, cleanup_assert]
            play=d/f'{case}.yml'; play.write_text(yaml.safe_dump([{
                'hosts':'localhost','connection':'local','gather_facts':False,'tasks':tasks}], sort_keys=False))
            env=os.environ.copy(); env.update({'ANSIBLE_CONFIG':str(d/'ansible.cfg'),
                'PATH':str(bindir)+':'+env['PATH'], 'RPM_CASE':case, 'CLEANUP_MARKER':str(marker)})
            result=subprocess.run(['ansible-playbook',str(play),'-i','localhost,'],cwd=d,env=env,
                                  text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
            require((result.returncode==0)==expected_ok,f'{case} audit result:\n{result.stdout}')
            require(marker.is_file(),f'{case} did not execute cleanup:\n{result.stdout}')
            if primary == 'RPM signature audit failed':
                require('Verify cryptographic RPM signatures' in result.stdout and
                        'Require successful audited RPM staging cleanup' not in result.stdout,
                        f'{case} cleanup masked primary failure:\n{result.stdout}')
            elif primary == 'cleanup failed':
                require('Require successful audited RPM staging cleanup' in result.stdout,
                        f'cleanup failure was not fatal:\n{result.stdout}')

def repo_enabled_contract_harness(install9_tasks):
    """Execute the production effective-enabled query against controlled DNF."""
    query = next(task for task in install9_tasks
                 if task.get('name') == 'Query effective enabled state of the official Zabbix repository')
    assertion = next(task for task in install9_tasks
                     if task.get('name') == 'Require exactly the enabled official Zabbix repository')
    with tempfile.TemporaryDirectory() as td:
        d=pathlib.Path(td); bindir=d/'bin'; bindir.mkdir()
        (d/'ansible.cfg').write_text('[defaults]\nretry_files_enabled=False\n')
        (bindir/'dnf').write_text('''#!/bin/sh
[ "$LC_ALL" = C ] && [ "$1" = -q ] && [ "$2" = repolist ] &&
  [ "$3" = --enabled ] && [ "$4" = zabbix ] && [ "$#" -eq 4 ] || exit 64
case "$DNF_CASE" in
  enabled) printf 'repo id                   repo name\\nzabbix                    Zabbix Official Repository - x86_64\\n' ;;
  disabled) printf 'repo id                   repo name\\n' ;;
  ambiguous) printf 'repo id                   repo name\\nzabbix                    Zabbix Official Repository - x86_64\\nzabbix-non-supported      Zabbix Official Repository non-supported - x86_64\\n' ;;
  wrong-repo) printf 'repo id                   repo name\\nzabbix-non-supported      Zabbix Official Repository non-supported - x86_64\\n' ;;
esac
''')
        (bindir/'dnf').chmod(0o755)
        query_copy=dict(query); query_copy.pop('become', None)
        for case, expected_ok in (('enabled',True), ('disabled',False),
                                  ('ambiguous',False), ('wrong-repo',False)):
            play=d/f'repo-{case}.yml'
            play.write_text(yaml.safe_dump([{'hosts':'localhost','connection':'local',
                'gather_facts':False,'tasks':[query_copy, assertion]}], sort_keys=False))
            env=os.environ.copy(); env.update({'ANSIBLE_CONFIG':str(d/'ansible.cfg'),
                'PATH':str(bindir)+':'+env['PATH'], 'DNF_CASE':case})
            result=subprocess.run(['ansible-playbook',str(play),'-i','localhost,'], cwd=d,
                                  env=env,text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
            require((result.returncode==0)==expected_ok,
                    f'{case} effective repository result:\n{result.stdout}')

def api_play(path, port, marker, version='1', psk='a'*64, identity='zabbix-agent2-app-01',
             adopt=False, proxy=None, expect='none'):
    task_copy = path.with_name('register_verify_test.yml')
    task_copy.write_text(text('tasks/shared/30_register_verify.yml')
                         .replace('      become: true\n', '      become: false\n')
                         .replace('        owner: root\n', '')
                         .replace('        group: root\n', ''))
    marker_copy = path.with_name('marker_validation_test.yml')
    marker_tasks = text('tasks/shared/00_validate.yml').split(
        '- name: Inspect versioned PSK marker before any target mutation\n', 1)[1]
    marker_copy.write_text(('---\n- name: Inspect versioned PSK marker before any target mutation\n' + marker_tasks)
                           .replace('  become: true\n', '  become: false\n')
                           .replace("      - not _zabbix_onboarding_psk_marker_stat.stat.exists or _zabbix_onboarding_psk_marker_stat.stat.pw_name == 'root'\n", '')
                           .replace("      - not _zabbix_onboarding_psk_marker_stat.stat.exists or _zabbix_onboarding_psk_marker_stat.stat.gr_name == 'root'\n", ''))
    content=f'''---
- hosts: localhost
  gather_facts: false
  vars:
    zabbix_onboarding_api_url: http://127.0.0.1:{port}/api_jsonrpc.php
    zabbix_onboarding_api_user: Admin
    zabbix_onboarding_api_password: secret
    zabbix_onboarding_api_delegate: localhost
    zabbix_onboarding_host_name: app-01
    zabbix_onboarding_visible_name: app-01
    zabbix_onboarding_management_ip: 192.0.2.20
    zabbix_onboarding_psk_identity: {identity}
    zabbix_onboarding_psk: {psk}
    zabbix_onboarding_psk_version: "{version}"
    zabbix_onboarding_adopt_existing: {str(adopt).lower()}
    zabbix_onboarding_psk_marker_path: {marker}
    zabbix_onboarding_host_group: Linux servers
    zabbix_onboarding_template: Linux by Zabbix agent
    _zabbix_onboarding_managed_tag: managed-by
    _zabbix_onboarding_managed_tag_value: zabbix-agent-onboarding
    _zabbix_onboarding_psk_version_tag: zabbix-psk-version
  tasks:
    - ansible.builtin.include_tasks: {marker_copy}
    - ansible.builtin.include_tasks: {task_copy}
    - ansible.builtin.assert:
        that:
          - {str(expect != 'create').lower()} or _zabbix_onboarding_create is changed
          - {str(expect != 'update').lower()} or _zabbix_onboarding_update is changed
          - {str(expect != 'none').lower()} or _zabbix_onboarding_create is not changed
          - {str(expect != 'none').lower()} or _zabbix_onboarding_update is not changed
'''
    path.write_text(content)
    env=os.environ.copy()
    env.update({'HTTP_PROXY':proxy or '', 'HTTPS_PROXY':proxy or '', 'ALL_PROXY':proxy or '', 'NO_PROXY':''})
    return subprocess.run(['ansible-playbook',str(path),'-i','localhost,','-c','local'],text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,env=env)

# Parse all YAML and preserve protected template dispatcher bytes.
for p in ROOT.rglob('*.yml'):
    if 'collections' not in p.parts:
        list(yaml.safe_load_all(p.read_text()))
for rel in ('tasks/main.yml', 'tasks/include-file.yml'):
    require(hashlib.sha256((ROOT/rel).read_bytes()).hexdigest() == PROTECTED_SHA256[rel], f'{rel} changed')

numbered = sorted({p.name for p in (ROOT/'tasks').glob('*/*.yml') if p.name[:2].isdigit()})
require(numbered == ['00_validate.yml','10_firewall.yml','20_install_configure.yml','30_register_verify.yml'], numbered)
for major in ('9', '10'):
    require((ROOT/f'tasks/Rocky-{major}/10_firewall.yml').is_file() and
            (ROOT/f'tasks/Rocky-{major}/20_install_configure.yml').is_file(),
            f'Rocky {major} stage placement')
require((ROOT/'tasks/Rocky-9/10_firewall.yml').read_bytes() ==
        (ROOT/'tasks/Rocky-10/10_firewall.yml').read_bytes(),
        'Rocky 9 firewall must be security-equivalent to Rocky 10')

req = yaml.safe_load(text('requirements.yml'))['collections']
expected = {'community.zabbix':'4.3.0','ansible.windows':'3.3.0','ansible.netcommon':'8.4.0','ansible.utils':'6.0.1','ansible.posix':'2.1.0','community.general':'12.4.0','community.mysql':'4.1.0','community.postgresql':'4.2.0','community.windows':'3.1.0'}
require({x['name']:x['version'] for x in req} == expected, 'collection lock mismatch')
require(ARTIFACT.is_file(), 'run tests/bootstrap-audit-artifacts.sh before the test suite')
require(hashlib.sha256(ARTIFACT.read_bytes()).hexdigest() == 'd30bbf022bc32bae89771f8d3611b31d9a524f5d384ff600067e7d0ba9480a5a', 'artifact checksum')
with tarfile.open(ARTIFACT) as t:
    agent = t.extractfile('roles/zabbix_agent/templates/agent.conf.j2').read().decode()
    configure = t.extractfile('roles/zabbix_agent/tasks/configure.yml').read().decode()
    selinux = t.extractfile('roles/zabbix_agent/tasks/selinux.yml').read().decode()
    redhat = t.extractfile('roles/zabbix_agent/vars/RedHat.yml').read().decode()
for token in ('ListenIP={{ zabbix_agent_listenip', 'Server={{ zabbix_agent_server', "ternary('', '# ') }}ServerActive=", 'TLSAccept={{ zabbix_agent_tlsaccept', 'TLSConnect={{ zabbix_agent_tlsconnect', 'TLSPSKFile={{ zabbix_agent_tlspskfile', 'TLSPSKIdentity={{ zabbix_agent_tlspskidentity'):
    require(token in agent, f'upstream template missing {token}')
require('mode: 0400' in configure and 'owner: zabbix' in configure, 'upstream PSK semantics')
require('selinux-policy-epel' in selinux, 'upstream EL10 defect changed')
require("zabbix-agent2', 'zabbix-agent') }}-{{ zabbix_agent_version }}.{{ zabbix_agent_version_minor }}" in redhat, 'package expression changed')

install = text('tasks/Rocky-10/20_install_configure.yml')
for token in ('community.zabbix.zabbix_repo','community.zabbix.zabbix_agent','apply:','no_log: true','diff: false','zabbix_agent_serveractive: null','zabbix_agent_statusport: null','zabbix_agent_tlsaccept: psk','zabbix_agent_tlsconnect: psk','zabbix_api_create_hosts: false','recursive=False','always:'):
    require(token in install, f'install contract missing {token}')
require('zabbix_agent_serveractive: "{{ zabbix_onboarding_server_ip }}"' not in install, 'active checks enabled')
rendered=[]
for line in agent.splitlines():
    if 'ServerActive=' in line: rendered.append('# ServerActive=')
    elif 'Server={{ zabbix_agent_server' in line: rendered.append('Server=192.0.2.10')
    elif 'ListenIP={{ zabbix_agent_listenip' in line: rendered.append('ListenIP=192.0.2.20')
    elif 'TLSAccept={{ zabbix_agent_tlsaccept' in line: rendered.append('TLSAccept=psk')
    elif 'TLSConnect={{ zabbix_agent_tlsconnect' in line: rendered.append('TLSConnect=psk')
require(rendered == ['ListenIP=192.0.2.20','Server=192.0.2.10','# ServerActive=','TLSAccept=psk','TLSConnect=psk'], rendered)

firewall = text('tasks/Rocky-10/10_firewall.yml')
for token in ("_zabbix_onboarding_broad_queries.rc != 1 or _zabbix_onboarding_broad_queries.stdout != 'no'",'--get-zone-of-interface=','ip, -j, address','--query-service=zabbix-agent','--query-port=10050/tcp','/32','--list-rich-rules','service name="zabbix-agent"','port port="10050"','_zabbix_onboarding_relevant_runtime_rules == [_zabbix_onboarding_rich_rule]','--permanent'):
    require(token in firewall, f'firewall contract missing {token}')
require('--add-service' not in firewall and '--add-port' not in firewall, 'broad firewall mutation')

for token in ('/etc/yum.repos.d/zabbix.repo','stable/rhel/10','RPM-GPG-KEY-ZABBIX-B5333005','zabbix-agent2-',"b5333005",'zabbix_onboarding_agent_evr','zabbix_agent2.conf','mode == \'0400\'','systemctl','unexpected non-management or auxiliary listener'):
    require(token in install, f'live verification contract missing {token}')
require('agent_evr: 2:8.0.0-release1.el10' in text('vars/main.yml'),
        'Agent2 EL10 EVR must include the audited RPM epoch')
live_rpm = 'zabbix-agent2-2:8.0.0-release1.el10|RSA/SHA512, Key ID d913219ab5333005'
require(live_rpm.startswith('zabbix-agent2-2:8.0.0-release1.el10|') and
        live_rpm.lower().endswith('b5333005'), 'epoch-bearing RPM fixture rejected')

# Rocky 9 uses the official Rocky repository path and the normal upstream EL9
# SELinux path; unlike EL10 it must not mask the SELinux fact.
install9 = text('tasks/Rocky-9/20_install_configure.yml')
for token in ('community.zabbix.zabbix_repo', 'community.zabbix.zabbix_agent',
              'stable/rocky/9', 'zabbix-selinux-policy-',
              'zabbix_onboarding_zabbix_selinux_policy_evr',
              'zabbix_onboarding_agent_evr', 'b5333005', 'apply:',
              'no_log: true', 'diff: false', 'zabbix_agent_serveractive: null',
              'zabbix_agent_statusport: null', 'zabbix_agent_tlsaccept: psk',
              'zabbix_agent_tlsconnect: psk', 'zabbix_api_create_hosts: false'):
    require(token in install9, f'Rocky 9 install contract missing {token}')
for forbidden in ('selinux-policy-targeted-extra', "'status': 'disabled'", 'recursive=False'):
    require(forbidden not in install9, f'Rocky 9 must use normal EL9 SELinux path: {forbidden}')

vars_text = text('vars/main.yml')
defaults_text = text('defaults/main.yml')
validation = text('tasks/shared/00_validate.yml')
for token in ('"9"', '"10"', '2:8.0.0-release1.el9',
              '2:8.0.0-release1.el10'):
    require(token in vars_text, f'per-major release map missing {token}')
require("ansible_distribution_major_version | string != '9' or ansible_architecture == 'x86_64'" in validation,
        'Rocky 9-only x86_64 platform validation missing')
require("_zabbix_onboarding_release_pins.get" in validation,
        'unsupported-major safe validation missing')
for public_name in ('zabbix_onboarding_agent_release',
                    'zabbix_onboarding_agent_evr',
                    'zabbix_onboarding_zabbix_selinux_policy_evr'):
    require(public_name in defaults_text and public_name in validation,
            f'fixed public release input not validated: {public_name}')
repo9 = text('tests/fixtures/zabbix-el9.repo')
require('baseurl = https://repo.zabbix.com/zabbix/8.0/stable/rocky/9/$basearch/' in repo9,
        'sanitized EL9 repository fixture mismatch')
require(not any(line.lower().startswith('enabled') for line in repo9.splitlines()),
        'sanitized EL9 renderer fixture must omit default enabled line')
require('gpgkey = file:///etc/pki/rpm-gpg/RPM-GPG-KEY-ZABBIX-B5333005' in repo9,
        'sanitized EL9 repository key mismatch')
for line in ('name = Zabbix Official Repository - $basearch', 'priority = 99',
             'sslverify = 1'):
    require(line in repo9, f'sanitized EL9 repository fixture missing {line}')

# Parse the production task tree so audit staging cannot create noisy changes or
# leak temporary RPMs on any failure before the upstream installer starts.
install9_tasks = yaml.safe_load(install9)
repo_include = next(task for task in install9_tasks
                    if task.get('name') == 'Configure pinned official Zabbix repositories')
repo_yum = repo_include.get('vars', {}).get('zabbix_repo_yum', [])
require(len(repo_yum) == 1 and repo_yum[0].get('enabled') is True,
        'EL9 repository input must explicitly set enabled true')
repo_identity = next(task for task in install9_tasks
                     if task.get('name') == 'Require exact official EL9 repository identity and signature policy')
repo_conditions = repo_identity['ansible.builtin.assert']['that']
require(any('enabled\\s*=\\s*0' in condition and 'is not search' in condition
            for condition in repo_conditions),
        'EL9 repository file validation must explicitly reject enabled=0')
repo_query = next(task for task in install9_tasks
                  if task.get('name') == 'Query effective enabled state of the official Zabbix repository')
require(repo_query.get('ansible.builtin.command', {}).get('argv') ==
        ['dnf', '-q', 'repolist', '--enabled', 'zabbix'] and
        repo_query.get('environment') == {'LC_ALL': 'C'} and
        repo_query.get('changed_when') is False,
        'EL9 effective repository query must be read-only, locale-stable, and argv-based')
repo_assert = next(task for task in install9_tasks
                   if task.get('name') == 'Require exactly the enabled official Zabbix repository')
repo_assertions = repo_assert['ansible.builtin.assert']['that']
require('_zabbix_onboarding_enabled_zabbix_repo.rc == 0' in repo_assertions and
        any("match', '^zabbix\\s'" in condition and 'length == 1' in condition
            for condition in repo_assertions) and
        any("match', '^zabbix(?:-|\\s)'" in condition and 'length == 1' in condition
            for condition in repo_assertions),
        'EL9 effective repository assertion must require one exact zabbix result')
staging_index = next((i for i, task in enumerate(install9_tasks)
                      if task.get('name') == 'Stage, audit, and install exact EL9 Zabbix RPMs'), None)
upstream_index = next((i for i, task in enumerate(install9_tasks)
                       if task.get('name') == 'Configure exact Agent2 package and PSK through pinned upstream role'), None)
require(staging_index is not None and upstream_index == staging_index + 2,
        'audit staging lifecycle and cleanup assertion must finish immediately before the upstream role')
assert staging_index is not None and upstream_index is not None
upstream_vars = install9_tasks[upstream_index].get('vars', {})
require(upstream_vars.get('zabbix_manage_repo') is False and
        upstream_vars.get('zabbix_agent_version') == '{{ zabbix_onboarding_zabbix_version }}' and
        upstream_vars.get('zabbix_agent_version_minor') == '{{ zabbix_onboarding_agent_release }}' and
        upstream_vars.get('zabbix_agent2') is True,
        'upstream role must target only the already-installed exact Agent2 release')
staging = install9_tasks[staging_index]
body = {task['name']: task for task in staging.get('block', [])}
cleanup_tasks = staging.get('always', [])
require(body['Create protected audited RPM staging directory'].get('changed_when') is False,
        'audit tempfile must be change-neutral')
require(body['Download exact audited EL9 Zabbix RPM artifacts'].get('changed_when') is False and
        'ansible.builtin.get_url' in body['Download exact audited EL9 Zabbix RPM artifacts'],
        'audit download must be change-neutral')
install_local = body['Install exact checksum-verified local Agent2 and policy RPMs']
install_dnf = install_local['ansible.builtin.dnf']
expected_local_paths = [
    '{{ _zabbix_onboarding_rpm_stage.path }}/zabbix-agent2-8.0.0-release1.el9.x86_64.rpm',
    '{{ _zabbix_onboarding_rpm_stage.path }}/zabbix-selinux-policy-8.0.0-release1.el9.x86_64.rpm',
]
require(install_dnf.get('name') == expected_local_paths and
        install_dnf.get('state') == 'present' and
        install_dnf.get('disablerepo') == '*' and
        install_dnf.get('enablerepo') == ['baseos', 'appstream', 'zabbix'] and
        install_dnf.get('disable_gpg_check') is True and
        'changed_when' not in install_local,
        'EL9 install must be one exact local two-RPM transaction using only approved repositories')
verify_installed = body['Verify installed Agent2 and policy match audited EVRs and signing key']
require(verify_installed.get('changed_when') is False and
        [item['name'] for item in verify_installed.get('loop', [])] ==
        ['zabbix-agent2', 'zabbix-selinux-policy'] and
        '%{RSAHEADER:pgpsig}' in verify_installed['ansible.builtin.command']['argv'][3],
        'installed EL9 artifacts must be verified inside the staging block')
block_names = [task.get('name') for task in staging['block']]
require(block_names.index('Verify cryptographic RPM signatures, exact EVRs, and RSA header key') <
        block_names.index('Install exact checksum-verified local Agent2 and policy RPMs') <
        block_names.index('Verify installed Agent2 and policy match audited EVRs and signing key'),
        'EL9 audit/install/installed-verification ordering is unsafe')
require(len(cleanup_tasks) == 1 and
        cleanup_tasks[0].get('name') == 'Remove audited RPM staging directory' and
        cleanup_tasks[0].get('changed_when') is False and
        cleanup_tasks[0].get('failed_when') is False and
        cleanup_tasks[0].get('ansible.builtin.command', {}).get('argv', [])[:3] == ['rm', '-rf', '--'],
        'change-neutral staging cleanup must be in the lifecycle always section')
require('_zabbix_onboarding_rpm_stage is defined' in cleanup_tasks[0].get('when', []) and
        '_zabbix_onboarding_rpm_stage.path is defined' in cleanup_tasks[0].get('when', []),
        'staging cleanup must safely follow even tempfile failure')
require('rescue' not in staging, 'audit lifecycle must not mask primary failures with rescue')
require(install9_tasks[staging_index + 1].get('name') == 'Require successful audited RPM staging cleanup' and
        install9_tasks[staging_index + 2].get('name') == 'Configure exact Agent2 package and PSK through pinned upstream role',
        'cleanup assertion must run only after a successful audit block and before upstream install')
require(not any(task.get('name', '').startswith('Verify exact installed Agent2')
                for task in install9_tasks[upstream_index + 1:]),
        'installed artifact verification must not be deferred until after upstream role execution')
download = body['Download exact audited EL9 Zabbix RPM artifacts']['ansible.builtin.get_url']
require(download['url'].startswith('https://repo.zabbix.com/zabbix/8.0/stable/rocky/9/x86_64/') and
        download['checksum'].startswith('sha256:'), 'EL9 artifacts must use exact HTTPS URLs and checksums')
require('dnf download' not in install9, 'optional dnf download plugin dependency remains')
audit_cmd = body['Verify cryptographic RPM signatures, exact EVRs, and RSA header key'][
    'ansible.builtin.shell']['cmd']
require("rpmkeys --checksig '" in audit_cmd and '--verbose' not in audit_cmd,
        'rpmkeys audit must use non-verbose output consumed by the signatures-OK assertion')
for token in ('501e584b5c868c3230538197ada3e1204cd7c91e899cc8af2db5ef6445399fc1',
              '4C3D6F2CC75F5146754FC374D913219AB5333005', 'ansible.builtin.rpm_key',
              'rpmkeys --checksig', 'rpm -Kv'):
    require(token in install9, f'EL9 signing trust contract missing {token}')
listener_contract_harness()
rpm_audit_contract_harness(install9_tasks)
repo_enabled_contract_harness(install9_tasks)

api = text('tasks/shared/30_register_verify.yml')
require(api.count('use_proxy: false') == 6, 'every API request must bypass proxies')
for token in ('result.sessionid','selectHostGroups','Authorization: "Bearer','userData: true','host.create','host.update','user.logout','zabbix-psk-version','always:','failed_when: false'):
    require(token in api or token in text('vars/main.yml'), f'API contract missing {token}')
for forbidden in ('result.token','selectGroups','tls_psk_identity]'):
    require(forbidden not in api, f'forbidden API contract {forbidden}')
require('item.json.error' not in api, 'loop failed_when references item instead of registered result')

# Marker policy model rejects a changed secret without a version bump.
def marker_ok(marker, version, psk, identity):
    lines=dict(x.split('=',1) for x in marker.strip().splitlines())
    return (lines['version'] != version or
            (lines['sha256'] == hashlib.sha256(psk.encode()).hexdigest() and
             lines['identity_sha256'] == hashlib.sha256(identity.encode()).hexdigest()))
m=('version=1\nsha256='+hashlib.sha256(('a'*64).encode()).hexdigest()+'\nidentity_sha256='+
   hashlib.sha256(b'zabbix-agent2-app-01').hexdigest()+'\n')
require(marker_ok(m,'1','a'*64,'zabbix-agent2-app-01'), 'stable marker')
require(not marker_ok(m,'1','b'*64,'zabbix-agent2-app-01'), 'same-version secret change accepted')
require(not marker_ok(m,'1','a'*64,'changed-identity'), 'same-version identity change accepted')
require(marker_ok(m,'2','b'*64,'changed-identity'), 'rotation rejected')

# Exercise exact Ansible API tasks against an HTTP fake API.
with tempfile.TemporaryDirectory() as td:
    d=pathlib.Path(td); state=d/'state.json'; log=d/'api.log'; play=d/'api.yml'; marker=d/'psk-state'
    port=free_port(); server=start_api(port,state,log)
    try:
        r=api_play(play,port,marker,expect='create'); require(r.returncode==0,r.stdout)
        create_reqs=requests(log); require(methods(log).count('host.create')==1 and methods(log).count('host.update')==0, methods(log))
        create_body=next(json.loads(x['body']) for x in create_reqs if json.loads(x['body'])['method']=='host.create')
        require(create_body['params']['tls_psk']=='a'*64 and create_body['params']['tls_psk_identity']=='zabbix-agent2-app-01','create PSK')
        require(all('interfaceid' not in interface for interface in create_body['params']['interfaces']),
                'create payload included an existing-only interfaceid')
        require(marker.stat().st_mode & 0o777 == 0o600, 'marker mode')
        require(marker.read_text() == m, repr(marker.read_text()))
        log.write_text(''); r=api_play(play,port,marker,expect='none'); require(r.returncode==0,r.stdout); require('host.update' not in methods(log), methods(log))
        log.write_text(''); r=api_play(play,port,marker,identity='changed-identity')
        require(r.returncode!=0, 'same-version identity change accepted')
        require('host.create' not in methods(log) and 'host.update' not in methods(log), methods(log))
        log.write_text(''); r=api_play(play,port,marker,version='2',identity='changed-identity',expect='update'); require(r.returncode==0,r.stdout)
        update=next(json.loads(x['body']) for x in requests(log) if json.loads(x['body'])['method']=='host.update')
        require(update['params']['tls_psk_identity']=='changed-identity','identity rotation omitted identity')
        require([interface.get('interfaceid') for interface in update['params']['interfaces']] == ['20000'],
                'PSK rotation omitted the existing interfaceid')
        s=json.loads(state.read_text()); s['host']['name']='drifted'; state.write_text(json.dumps(s)); log.write_text('')
        r=api_play(play,port,marker,version='2',identity='changed-identity',expect='update'); require(r.returncode==0,r.stdout)
        update=next(json.loads(x['body']) for x in requests(log) if json.loads(x['body'])['method']=='host.update')
        require('tls_psk' not in update['params'] and 'tls_psk_identity' not in update['params'],'readable drift resent PSK')
        require([interface.get('interfaceid') for interface in update['params']['interfaces']] == ['20000'],
                'readable drift omitted the existing interfaceid')
        # Simulate interrupted v2 API rotation while the durable marker remains at v1.
        marker.write_text(m); s=json.loads(state.read_text())
        for tag in s['host']['tags']:
            if tag['tag']=='zabbix-psk-version': tag['value']='2'
        state.write_text(json.dumps(s)); log.write_text('')
        r=api_play(play,port,marker,version='2',psk='b'*64)
        require(r.returncode!=0,'interrupted same-version managed host accepted stale marker')
        require('Bump zabbix_onboarding_psk_version to force a safe rotation' in r.stdout, r.stdout)
        require('host.update' not in methods(log), methods(log))
        log.write_text(''); r=api_play(play,port,marker,version='3',psk='c'*64,expect='update'); require(r.returncode==0,r.stdout)
        update=next(json.loads(x['body']) for x in requests(log) if json.loads(x['body'])['method']=='host.update')
        require(update['params']['tls_psk']=='c'*64,'bumped recovery omitted PSK')
        marker.unlink(); log.write_text('')
        r=api_play(play,port,marker,version='3',psk='c'*64)
        require(r.returncode!=0,'managed same-version host accepted absent marker')
        require('host.update' not in methods(log), methods(log))
        s=json.loads(state.read_text()); s['duplicate']=True; state.write_text(json.dumps(s)); log.write_text('')
        r=api_play(play,port,marker,version='3',psk='c'*64); require(r.returncode!=0,'duplicate accepted')
        s['duplicate']=False; s['host']['tags']=[]; state.write_text(json.dumps(s)); log.write_text('')
        r=api_play(play,port,marker,version='3',psk='c'*64); require(r.returncode!=0,'unowned accepted')
        log.write_text(''); r=api_play(play,port,marker,version='3',psk='c'*64,adopt=True,expect='update'); require(r.returncode==0,r.stdout)
        update=next(json.loads(x['body']) for x in requests(log) if json.loads(x['body'])['method']=='host.update')
        require('tls_psk' in update['params'],'adoption omitted PSK')
        require([interface.get('interfaceid') for interface in update['params']['interfaces']] == ['20000'],
                'adoption omitted the existing interfaceid')
    finally:
        server.terminate(); server.wait()

# Hostile proxy must receive no delegated loopback API requests.
with tempfile.TemporaryDirectory() as td:
    d=pathlib.Path(td); state=d/'state.json'; direct=d/'direct.log'; capture=d/'proxy.log'; play=d/'api.yml'; marker=d/'psk-state'
    direct_port=free_port(); proxy_port=free_port(); direct_server=start_api(direct_port,state,direct); proxy_server=start_api(proxy_port,d/'pstate.json',capture,True)
    try:
        r=api_play(play,direct_port,marker,proxy=f'http://127.0.0.1:{proxy_port}',expect='create'); require(r.returncode==0,r.stdout)
        require(not capture.exists() or capture.read_text()=='','API request reached hostile proxy')
    finally:
        direct_server.terminate(); proxy_server.terminate(); direct_server.wait(); proxy_server.wait()

# Installed-role syntax and controller-only execution.
with tempfile.TemporaryDirectory() as td:
    h=pathlib.Path(td); (h/'roles').mkdir(); shutil.copytree(ROOT,h/'roles/tuxbull.zabbix_agent')
    (h/'ansible.cfg').write_text('[defaults]\nroles_path=roles\nretry_files_enabled=False\n')
    env=os.environ.copy()
    env.update({
        'PATH': str(pathlib.Path(shutil.which('ansible-playbook')).parent)+':/usr/bin:/bin',
        'HOME': str(h),
        'ANSIBLE_CONFIG': str(h/'ansible.cfg'),
        'ANSIBLE_COLLECTIONS_PATH': str(ROOT/'collections'),
        'PWD': str(h),
    })
    play=str(h/'roles/tuxbull.zabbix_agent/tests/test.yml')
    for extra in (['--syntax-check'],[]):
        result=subprocess.run(['ansible-playbook',play,'-i','localhost,','-c','local']+extra,cwd=h,env=env,text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
        require(result.returncode == 0, result.stdout)
    validation_play=h/'validation-refusal.yml'
    validation_play.write_text('''---
- name: Exercise one invalid controller-side validation case
  hosts: localhost
  gather_facts: false
  vars:
    ansible_distribution: "{{ test_distribution | default('Rocky') }}"
    ansible_distribution_major_version: "{{ test_major | default('9') }}"
    ansible_architecture: "{{ test_architecture | default('x86_64') }}"
    ansible_selinux: {status: enabled, mode: enforcing}
    ansible_facts:
      distribution: "{{ test_distribution | default('Rocky') }}"
      distribution_major_version: "{{ test_major | default('9') }}"
      architecture: "{{ test_architecture | default('x86_64') }}"
      os_family: RedHat
      selinux: {status: enabled, mode: enforcing}
    zabbix_onboarding_validation_only: true
    zabbix_onboarding_api_delegate: zabbix-server
    zabbix_onboarding_api_password: ValidationPasswordNotUsed
    zabbix_onboarding_server_ip: 192.0.2.10
    zabbix_onboarding_management_ip: 192.0.2.20
    zabbix_onboarding_psk: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
    zabbix_onboarding_psk_version: "1"
  roles:
    - role: tuxbull.zabbix_agent
''')
    validation_cases = (
        ('non-Rocky distribution', {'test_distribution': 'AlmaLinux'}),
        ('Rocky 9 non-x86_64 architecture', {'test_architecture': 'aarch64'}),
        ('unsupported major', {'test_major': '8'}),
        ('wrong agent EVR', {'zabbix_onboarding_agent_evr': '2:8.0.0-release2.el9'}),
        ('mismatched agent release', {'zabbix_onboarding_agent_release': '0-release2.el9'}),
        ('malformed agent release', {'zabbix_onboarding_agent_release': '../../bad'}),
        ('mismatched Zabbix SELinux policy EVR', {
            'zabbix_onboarding_zabbix_selinux_policy_evr': '2:8.0.0-release2.el9'}),
        ('EL9 unexpected targeted-extra EVR', {
            'zabbix_onboarding_selinux_policy_targeted_extra_evr': '42.1.27-2.el10_3.2'}),
        ('EL10 mismatched targeted-extra EVR', {
            'test_major': '10',
            'zabbix_onboarding_selinux_policy_targeted_extra_evr': '42.1.27-1.el10'}),
    )
    for case_name, case_vars in validation_cases:
        refusal=subprocess.run(
            ['ansible-playbook',str(validation_play),'-i','localhost,','-c','local',
             '-e',json.dumps(case_vars)], cwd=h,env=env,text=True,
            stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
        lowered=refusal.stdout.lower()
        require(refusal.returncode != 0 and
                'Refusing unsafe or unsupported Zabbix Agent2 onboarding input.' in refusal.stdout and
                'undefined' not in lowered and 'traceback' not in lowered,
                f'{case_name} did not fail cleanly:\n{refusal.stdout}')
    rocky10_non_x86=subprocess.run(
        ['ansible-playbook',str(validation_play),'-i','localhost,','-c','local',
         '-e',json.dumps({'test_major':'10','test_architecture':'aarch64'})],
        cwd=h,env=env,text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
    require(rocky10_non_x86.returncode == 0,
            f'Rocky 10 architecture scope was narrowed:\n{rocky10_non_x86.stdout}')

print('PASS: role contracts, passive config, marker policy, fake API lifecycle, proxy isolation, and validation harness')
