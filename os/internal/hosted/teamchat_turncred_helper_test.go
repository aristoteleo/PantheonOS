package hosted

import "context"

// asTurn is an agent request made by the agent's turn, as the node's
// pantheon-team script makes it: with the running turn's id and credential.
// When no turn runs (a test of what a command does, not of when), the
// request runs in a short turn of its own that works for the agent's owner.
// A request that names its turn (req.Turn) is sent as it is.
//
// The running turn can end between reading its credential here and the
// request reaching Team Chat, which then refuses it as a command of no
// running turn. The request is made once more, in a turn of its own.
func (t *TeamChat) asTurn(ctx context.Context, fid string, req agentRequest) agentReply {
	if req.Turn != "" {
		return t.AgentRequest(ctx, fid, req)
	}
	out, borrowed := t.asTurnOnce(ctx, fid, req)
	if borrowed && out.Code != 0 && out.Text == errNoTurn {
		out, _ = t.asTurnOnce(ctx, fid, req)
	}
	return out
}

// asTurnOnce makes the request with the running turn's credential (borrowed)
// or, when no turn runs, in a short turn of its own.
func (t *TeamChat) asTurnOnce(ctx context.Context, fid string, req agentRequest) (agentReply, bool) {
	fl, err := t.lockFleet(ctx, fid)
	if err != nil {
		return t.AgentRequest(ctx, fid, req), false
	}
	var made *tcTurn
	borrowed := false
	if tr := fl.turns[req.MID]; tr != nil {
		req.Turn, req.Cred, borrowed = tr.ID, tr.Cred, true
	} else if m := fl.members[req.MID]; m != nil && m.agent() {
		made = &tcTurn{ID: "t-test", Cred: newTurnCred(), WorksFor: ownerOf(m), State: "running", NodeID: m.NodeID}
		fl.turns[req.MID] = made
		req.Turn, req.Cred = made.ID, made.Cred
	}
	fl.mu.Unlock()
	out := t.AgentRequest(ctx, fid, req)
	if made != nil {
		if fl, err := t.lockFleet(ctx, fid); err == nil {
			if fl.turns[req.MID] == made {
				delete(fl.turns, req.MID)
			}
			fl.mu.Unlock()
			t.kick(fid, req.MID)
		}
	}
	return out, borrowed
}
