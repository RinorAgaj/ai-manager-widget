"""Native tools authenticate themselves. Never forward shell credentials."""
import os


def clean(base=None):
    source = os.environ if base is None else base
    keep = set("SYSTEMROOT WINDIR USERPROFILE HOMEDRIVE HOMEPATH HOME APPDATA LOCALAPPDATA "
               "PATH TEMP TMP COMSPEC PATHEXT PROGRAMDATA PROGRAMFILES PROGRAMFILES(X86) "
               "PROGRAMW6432 SYSTEMDRIVE PROCESSOR_ARCHITECTURE USERNAME COMPUTERNAME "
               "PSMODULEPATH PUBLIC NUMBER_OF_PROCESSORS COMMONPROGRAMFILES".split())
    return {k: v for k, v in source.items() if k.upper() in keep}


def account_env(account, base=None):
    env = clean(base)
    if account['provider'] == 'codex':
        env['CODEX_HOME'] = account['home']
    if account['provider'] == 'claude':
        env['CLAUDE_CONFIG_DIR'] = account['home']
    return env
