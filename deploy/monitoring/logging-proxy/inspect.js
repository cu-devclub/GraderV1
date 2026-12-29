// Alloy's log tailer needs inspect: return only the fields it reads, never env/cmd/mounts
async function inspect(r) {
    const reply = await r.subrequest('/_inspect' + r.uri);
    if (reply.status !== 200) {
        r.return(reply.status);
        return;
    }
    const c = JSON.parse(reply.responseText);
    r.headersOut['Content-Type'] = 'application/json';
    r.return(200, JSON.stringify({
        Id: c.Id,
        State: { Status: c.State.Status, Running: c.State.Running,
                 StartedAt: c.State.StartedAt, FinishedAt: c.State.FinishedAt },
        Config: { Tty: c.Config.Tty },
    }));
}
export default { inspect };
