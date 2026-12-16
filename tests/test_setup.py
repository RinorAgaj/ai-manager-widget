"""Offline setup, synthetic providers and immutable delivery targets."""
from copy import deepcopy
import json
from pathlib import Path
import time

import pytest

from core import (app_paths, automation_service, config as c, environment, jobs as j,
                  launch, session_service, session_queue, tools)
from tests.helpers import SID
from ui.setup import Setup
from ui.floating_pill import FloatingQuotaPill


def apply(accounts=None, **options):
    settings = dict(deepcopy(c.DEFAULT_SETTINGS), accounts=accounts or [], **options)
    c.save_settings(settings)
    c.apply_path_overrides(settings)
    return settings


@pytest.fixture
def service(tmp_path,qapp):
    s = automation_service.AutomationService(tmp_path/'jobs.db')
    s.tick_timer.stop()
    yield s
    s.begin_shutdown()
    s.store.close()


@pytest.mark.parametrize('providers', [[], ['codex'], ['claude'], ['agy'], ['gemini'], ['custom'],
                                       ['codex','gemini','custom','agy','claude']])
def test_first_run_round_trip(qapp,providers,tmp_path):
    apply()
    setup = Setup(detect=False)
    assert not any(w.isChecked() for w in setup.picks.values())
    for p in providers:
        setup.picks[p].setChecked(True)
    setup.advance()
    project = tmp_path / 'Demo work 日本語'
    project.mkdir()
    setup.add_folder(project)
    setup.advance()
    setup.advance()
    setup.minutes.setValue(43)
    setup.advance()
    setup.advance()
    saved = c.load_settings()
    assert saved['configured'] and len(saved['agents']) == len(providers)
    assert saved['paths']['project_dir'] == str(project)
    assert saved['default_minutes'] == 43
    c.apply_path_overrides(saved)
    pill = FloatingQuotaPill()
    assert set(pill._cells) == set(c.ACTIVE_ACCOUNTS)
    pill.close_pill()
    again = Setup(detect=False)
    assert {p for p,w in again.picks.items() if w.isChecked()} == set(providers)
    again.offline()
    again.reject()
    assert c.load_settings()==saved


def test_save_error_leaves_current_settings(qapp,monkeypatch):
    saved = apply()
    dialog = Setup(detect=False)
    dialog.data['configured'] = True
    from core import fs_util
    def fail(*a):
        raise OSError('disk full')
    monkeypatch.setattr(fs_util,'atomic_write_text',fail)
    with pytest.raises(OSError):
        dialog.apply()
    assert c.load_settings()==saved


def test_unrelated_edits_survive_setup(qapp):
    apply()
    dialog = Setup(detect=False)
    c.update_settings(lambda d:d.update(prompt_presets=['Newer']))
    dialog.apply()
    assert c.load_settings()['prompt_presets']==['Newer']


def test_unknown_providers_rejected(service):
    assert c.provider_of('no_such_id') is None
    with pytest.raises(ValueError):
        launch.build_argv(launch.LaunchSpec('unknown','SAMPLE'),False)
    with pytest.raises(ValueError):
        service.schedule_message(dict(provider='other',account='SAMPLE',session_id=SID),'Hello',{'mode':'now'})
    with pytest.raises(ValueError):
        session_queue.live_lookup('other','SAMPLE',SID)


def test_account_order_color_and_rename_preserve_target(tmp_path):
    settings = c.load_settings()
    original = c.fingerprint(settings,'SAMPLE')
    settings['accounts'].reverse()
    c.find(settings,'accounts','SAMPLE').update(name='New',color='#ffffff')
    assert c.fingerprint(settings,'SAMPLE')==original
    c.find(settings,'accounts','SAMPLE')['home'] = str(tmp_path/'different')
    assert c.fingerprint(settings,'SAMPLE')!=original
    c.find(settings,'accounts','SAMPLE')['enabled'] = False
    with pytest.raises(ValueError):
        c.fingerprint(settings,'SAMPLE')


def test_stale_keypress_is_inert(service,monkeypatch):
    from core import console_input
    monkeypatch.setattr(console_input,'send',lambda *a:pytest.fail('Unexpected keypress'))
    job=service.store.add('enter',time.time(),'now',{})
    service.tick()
    assert service.store.get(job.id).state==j.EXPIRED
    assert 'enter' not in service.summary()


@pytest.mark.parametrize('changed',[{'pid':8},{'created':4},{'ambiguous':True},{'exe':'other.exe'}])
def test_enter_target_revalidation(service,monkeypatch,changed):
    from core import console_input
    live=dict(pid=7,created=1,exe='codex.exe',console=True)
    s = dict(live,provider='codex',account='SAMPLE',session_id=SID)
    service.schedule_message(s,'',{'mode':'now'},enter_only=True)
    monkeypatch.setattr(console_input,'send',lambda *a:pytest.fail('Stale terminal'))
    monkeypatch.setattr(session_queue,'live_lookup',lambda *a:dict(live,**changed))
    job=service.core.due_jobs()[0]
    service.dispatch_message(job)
    assert service.store.get(job.id).state==j.BLOCKED


@pytest.mark.parametrize('change',['remove','disable','home'])
def test_queue_review_on_account_edit(service,change,tmp_path):
    jobs=[]
    for provider,account in [('codex','SAMPLE'),('claude','CLAUDE')]:
        s=dict(provider=provider,account=account,session_id=SID)
        jobs.append(service.schedule_message(s,'Hello',{'mode':'duration','minutes':5}))
    assert jobs[0].session_ref!=jobs[1].session_ref
    d=c.load_settings()
    a=c.find(d,'accounts','SAMPLE')
    if change=='remove':
        d['accounts'].remove(a)
    elif change=='home':
        a['home']=str(tmp_path/'elsewhere')
    else:
        a['enabled']=False
    c.save_settings(d)
    service.review_targets()
    assert [service.store.get(x.id).state for x in jobs]==[j.BLOCKED,j.SCHEDULED]


def test_custom_argv_and_job_binding(tmp_path,service):
    exe = tmp_path/'Test App.exe'
    exe.touch()
    project=dict(id='p',path=str(tmp_path),name='Work')
    a=c.make_account('custom')
    agent=dict(id='tool',name='Test',exe=str(exe),account=a['id'],project='p',
               args=['--cwd','{project}','--text={prompt}','{model}','{effort}'])
    data=apply([a],agents=[agent],projects=[project])
    spec=launch.LaunchSpec('custom',a['id'],agent_id='tool',project_id='p',
        cwd=str(tmp_path),prompt='中文 "a" & whoami | $x {model}',model='small',effort='low')
    assert launch.build_argv(spec)==[str(exe),'--cwd',str(tmp_path),'--text='+spec.prompt,'small','low']
    job=service.schedule_agent(spec,{'mode':'duration','minutes':10})
    assert spec.prompt not in launch.preview(spec)
    project['path']=str(tmp_path/'changed')
    c.save_settings(data)
    service.review_targets()
    assert service.store.get(job.id).state==j.BLOCKED


@pytest.mark.parametrize('provider',['gemini','agy'])
def test_google_launch_without_codex(service,provider,tmp_path,monkeypatch):
    a=c.make_account(provider)
    apply([a])
    monkeypatch.setattr(tools,'command',lambda key,paths:[key+'.exe'])
    spec=launch.LaunchSpec(provider,a['id'],cwd=str(tmp_path),model='m',prompt='hello')
    assert launch.build_argv(spec)==[provider+'.exe','--model','m','--prompt-interactive','hello']
    job=service.schedule_agent(spec,{'mode':'now'})
    assert job.kind==j.KIND_AGENT
    with pytest.raises(ValueError):
        service.run_primer_now(a['id'])
    spec.action='resume'
    spec.session_id=SID
    if provider=='gemini':
        monkeypatch.setattr(tools,'gemini_uuid',lambda _:False)
        with pytest.raises(ValueError):
            launch.build_argv(spec)
    else:
        assert '--conversation' in launch.build_argv(spec)


def test_antigravity_cache_limits_to_selected_projects(tmp_path):
    cache=tmp_path/'cache.json'
    cache.write_text(json.dumps({str(tmp_path):SID,'unselected':'other'}))
    sessions=session_service.antigravity_sessions('one',[dict(path=str(tmp_path),name='Example')],cache)
    assert sessions[0].ref==('agy','one',SID) and len(sessions)==1


def test_github_access_and_clone_safety(tmp_path,monkeypatch):
    monkeypatch.setattr(tools,'command',lambda key,paths:[key+'.exe'])
    answers=iter(['sample-user','example/project\n--bad/repo\nexample/more'])
    monkeypatch.setattr(tools,'output',lambda *a,**kw: next(answers))
    user,repos=tools.github({},True)
    assert user=='sample-user' and repos==['example/project','example/more']
    dest=tmp_path/'Work folder é'
    cmd,env,stage=tools.clone_command({},repos[0],dest)
    assert cmd[1:4]==['repo','clone','example/project'] and stage.parent==tmp_path
    assert env['GIT_TERMINAL_PROMPT']=='0'
    dest.mkdir()
    with pytest.raises(ValueError):
        tools.clone_command({},repos[0],dest)
    with pytest.raises(ValueError):
        tools.clone_command({},'../x',tmp_path/'other')


def test_expired_login_and_failed_installs(monkeypatch):
    def unavailable(*args,**kwargs):
        raise ValueError('offline')
    monkeypatch.setattr(tools,'command',unavailable)
    assert not tools.detect('git',{})[0]
    with pytest.raises(ValueError):
        tools.install_command('git',{})
    with pytest.raises(ValueError):
        tools.github({},True)
    assert environment.clean({'PATH':'p','API_KEY':'unrelated','GITHUB_TOKEN':'unrelated'})=={'PATH':'p'}


def test_no_account_no_history(monkeypatch,tmp_path):
    apply()
    monkeypatch.setattr(session_service.live_sessions,'claude_live_sessions',lambda *a,**k:pytest.fail('inactive'))
    assert not session_service.discover_unified()[0]
    assert app_paths.data_dir().is_relative_to(tmp_path)
    assert Path(c._settings_path()).parent==app_paths.data_dir()



def test_signed_out_and_version_checks(monkeypatch):
    monkeypatch.setattr(tools,'command',lambda key,paths:[key+'.exe'])
    monkeypatch.setattr(tools,'output',lambda *a,**k:'{"loggedIn":false}')
    assert tools.status(c.make_account('claude'),{})=='Signed out'
    monkeypatch.setattr(tools,'output',lambda *a,**k:'codex-cli 1.2.3')
    assert tools.detect('codex',{})==(True,'1.2.3')
    assert '--exact' in tools.install_command('codex',{})
    assert 'OpenAI.Codex' in tools.install_command('codex',{})


def test_github_clone_process(qapp, tmp_path, monkeypatch):
    import sys
    from PyQt6.QtWidgets import QFileDialog
    from PyQt6.QtTest import QTest
    setup = Setup(detect=False)
    setup.repos.addItem('example/demo')
    setup.repos.setCurrentRow(0)
    target = tmp_path/'Folder with spaces α'
    target.mkdir()
    monkeypatch.setattr(QFileDialog,'getExistingDirectory',lambda *a:str(target))
    monkeypatch.setattr('ui.setup.ask',lambda *a:True)
    fake = tmp_path/'stub.py'
    fake.write_text("from pathlib import Path\nimport sys\nPath(sys.argv[4]).mkdir()\n")
    monkeypatch.setattr(tools,'command',lambda name,paths:[sys.executable,str(fake)])
    setup.clone()
    for _ in range(200):
        if not setup.proc:
            break
        QTest.qWait(25)
    assert (target/'demo').is_dir()
    assert setup.data['projects'][-1]['path']==str(target/'demo')
    setup.operation([sys.executable,'-c','raise SystemExit(2)'],environment.clean(),
                    lambda: pytest.fail('failure reported as success'),'Install fixture')
    for _ in range(200):
        if not setup.proc:
            break
        QTest.qWait(25)
    assert 'failed' in setup.message.text()


def test_unavailable_agent_cannot_retarget(service,tmp_path,monkeypatch):
    monkeypatch.setattr(launch.cli_resolver,'codex_argv',lambda args:['codex.exe']+args)
    data=c.load_settings()
    data['agents']=[dict(id='selected',account='SAMPLE',name='My agent')]
    c.save_settings(data)
    spec=launch.LaunchSpec('codex','SAMPLE',agent_id='selected',cwd=str(tmp_path))
    job=service.schedule_agent(spec,{'mode':'now'})
    data['agents'][0]['account']='STUDIO'
    c.save_settings(data)
    service.dispatch_agent(service.core.due_jobs()[0])
    assert service.store.get(job.id).state==j.BLOCKED


def test_custom_agent_from_wizard(qapp,tmp_path,service):
    from ui.agents_page import AgentsPage
    apply()
    wizard=Setup(detect=False)
    wizard.picks['custom'].setChecked(True)
    wizard.advance()
    exe=tmp_path/'agent.exe'
    exe.touch()
    wizard.data['agents'][0].update(exe=str(exe),args=['{prompt}'],preset='Check files')
    wizard.add_folder(tmp_path)
    wizard.advance()
    wizard.advance()
    wizard.advance()
    wizard.apply()
    c.apply_path_overrides()
    page=AgentsPage(service,None)
    assert launch.build_argv(page._spec())==[str(exe),'Check files']
    page.close()
