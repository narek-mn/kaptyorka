"""The hub guide a session hears at start, so the agent can say where team work belongs when a
request needs the team. Built on this machine from the session's own state alone (off, the
folder's project, the person's team projects as the bridge last saved them): no hub call, and
nothing about the folder or the session goes up. CAP bounds every text."""
from typing import List, Optional

from kaptyorka import paths

CAP = 500  # characters per session start, on top of nothing (personal, off) or the hub's brief
HEAD = "kaptyorka hub: "


def _command(key: str) -> str:
    from kaptyorka import offhub

    return offhub.hub_command(key)


def personal(key: str, mine: Optional[List[str]]) -> str:
    """A folder that is no team project: that it stays personal, and where team work belongs.
    mine: their team projects (None when unknown)."""
    def text(have: str) -> str:
        return (f"{HEAD}this folder is personal; nothing from it goes to the hub, and it cannot be"
                f" switched on. Only when the user's request touches a team project, a teammate,"
                f" a team machine or the hub, say once (not every turn) that team work belongs in"
                f" an agent opened in that team project's folder{have}: on a team machine, or their"
                f" own copy (the box). Say nothing of this for personal work.")

    if mine is None:
        return text("")
    if not mine:
        return text(" (they have no team project role yet; the admin gives roles)")
    names = list(mine)
    while names:
        more = ", ..." if len(names) < len(mine) else ""
        out = text(f" (theirs: {', '.join(names)}{more})")
        if len(out) <= CAP:
            return out
        names.pop()
    return text("")


def state(key: str, project: str, why: str, off: bool) -> str:
    """The first line where a tool shows no hub indicator: on or off, and for what."""
    if off:
        return f"Hub: OFF (switched off for this session; {_command(key)} on brings it back)"
    if why == paths.NOT_TEAM:
        return "Hub: OFF (personal folder)"
    if why:
        return "Hub: OFF (no team project list from the hub yet)"
    return f"Hub: ON for {paths.team_name(project)}"


def off(key: str) -> str:
    what = "folder" if key.startswith("cursor:") else "session"
    return f"{HEAD}this {what} is off the hub; {_command(key)} on brings it back."


def on_hub(key: str) -> str:
    """The one local line added to the hub's start brief."""
    hub = _command(key)
    from kaptyorka import offhub

    what = "folder" if key.startswith("cursor:") else "session"
    if offhub.shared_machine():
        return (f"{HEAD}this is a team machine, so this {what} is on the hub. Every session here"
                f" is, in any folder. To take only this {what} off the hub: {hub} off ({hub} on"
                f" brings it back).")
    return (f"{HEAD}for private work here, suggest {hub} off: then nothing from this {what}"
            f" goes to the hub ({hub} on brings it back).")
