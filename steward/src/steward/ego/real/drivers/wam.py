"""Trusted WAM adapters shared by console configuration, device display and worker dispatch."""
from . import veomni, veomni_script

# A deployment selects a registered driver. Never import an adapter named by a tool.
ADAPTERS = {'veomni-script': veomni_script, 'veomni-web': veomni}


def adapter(deployment):
    name = deployment.get('adapter') if isinstance(deployment, dict) else None
    if not isinstance(name, str) or name not in ADAPTERS:
        raise ValueError('wam.adapter 必须为 ' + '、'.join(ADAPTERS))
    return ADAPTERS[name]
