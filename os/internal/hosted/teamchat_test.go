package hosted

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"github.com/aristoteleo/pantheonos/os/codingagents"
	"net"
	"os"
	"path"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/aristoteleo/pantheonos/os/internal/apptransport"
	"github.com/aristoteleo/pantheonos/os/internal/auth"
	"github.com/aristoteleo/pantheonos/os/internal/deployments"
	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
)

// fakeAgents is a node's Coding Agents service as Team Chat uses it: each
// turn ends at once with the reply the test sets (or an error).
type fakeAgents struct {
	mu      sync.Mutex
	online  map[string]bool
	gone    map[string]bool      // its record is gone (heartbeat stopped)
	deaf    map[string]bool      // online by its record, but nothing answers calls
	seen    map[string]time.Time // last heartbeat
	resume  string               // agent_send refuses to resume a session with this error
	sendErr string               // agent_send refuses every turn with this error
	sandbox string               // team_setup's sandbox: "" seatbelt, "none" (no sandbox), "old" (a node without it)
	prompts []string
	sends   []map[string]any
	reply   func(prompt string) (text, errText string)
	hold    bool  // turns run until released
	held    []any // a held turn's events (default: a running npm test)
	release chan struct{}
	convs   map[string][]map[string]any
	stopped []string
	// stopCuts: agent_stop also stops the node's service, so the turn ends
	// as one it cut off ("Interrupted: …") instead of a plain stop.
	stopCuts bool
	deletes  []map[string]any // agent_delete calls (an agent deleted with its conversation)
	setups   []map[string]any
	files    map[string]int64
	detect   []any
	seq      int
	// fleets: each node's Fleet (nil: every node is in every Fleet); a node
	// asked for through another Fleet is not listed there and does not
	// answer. calls: "fleet node method" of each call.
	fleets map[string]string
	calls  []string
}

// inFleet: node is in fleet (always, unless fleets says otherwise).
func (f *fakeAgents) inFleet(fleet, node string) bool {
	if f.fleets == nil {
		return true
	}
	have, ok := f.fleets[node]
	return !ok || have == fleet
}

func newFakeAgents() *fakeAgents {
	return &fakeAgents{online: map[string]bool{"n_mac": true, "n_ws": true}, convs: map[string][]map[string]any{},
		files: map[string]int64{}, release: make(chan struct{}, 16),
		reply: func(string) (string, string) { return "Done.", "" },
		detect: []any{map[string]any{"id": "claude", "conversation": true, "signed_in": true},
			map[string]any{"id": "codex", "conversation": true}, map[string]any{"id": "gemini", "conversation": true, "signed_in": false}}}
}

func (f *fakeAgents) Node(_ context.Context, fleet string, id string) (TeamNode, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.gone[id] || !f.inFleet(fleet, id) {
		return TeamNode{ID: id}, nil
	}
	kind := "machine"
	if id == "n_ws" {
		kind = "sandbox"
	}
	_, listed := f.online[id]
	return TeamNode{ID: id, Name: "Node-" + id + ".local", Kind: kind, OS: "linux", Online: f.online[id], Seen: f.seen[id], Listed: listed}, nil
}

func (f *fakeAgents) Call(_ context.Context, fleet string, node, method string, args map[string]any, _ time.Duration) (map[string]any, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.calls = append(f.calls, fleet+" "+node+" "+method)
	if !f.inFleet(fleet, node) {
		return nil, fmt.Errorf("node %s is not a member of this user", node)
	}
	if !f.online[node] || f.gone[node] {
		return nil, fmt.Errorf("The node is offline; reconnect it before accessing its services")
	}
	if f.deaf[node] {
		return nil, fmt.Errorf("nats: no responders available for request")
	}
	switch method {
	case "agents_detect":
		return map[string]any{"success": true, "agents": f.detect, "home": "/home/me"}, nil
	case "team_setup":
		f.setups = append(f.setups, args)
		folder := str(args["folder"])
		if folder == "~" || strings.HasPrefix(folder, "~/") {
			folder = "/home/me" + strings.TrimPrefix(folder, "~")
		}
		if strings.HasPrefix(folder, "/") {
			folder = path.Clean(folder)
		}
		out := map[string]any{"success": true, "folder": folder, "home": folder == "/home/me", "root": folder == "/"}
		switch f.sandbox {
		case "":
			out["sandbox"] = map[string]any{"kind": "seatbelt", "why": ""}
		case "none":
			out["sandbox"] = map[string]any{"kind": "", "why": "no sandbox on this system"}
		}
		return out, nil
	case "team_file_put":
		f.files[str(args["name"])] += int64(len(str(args["data"])))
		return map[string]any{"success": true}, nil
	case "agent_send":
		if f.sendErr != "" {
			return map[string]any{"success": false, "error": f.sendErr}, nil
		}
		if f.resume != "" && str(args["conversation_id"]) != "" {
			return map[string]any{"success": false, "error": f.resume}, nil
		}
		f.sends = append(f.sends, args)
		f.prompts = append(f.prompts, str(args["prompt"]))
		id := str(args["conversation_id"])
		if id == "" {
			f.seq++
			id = fmt.Sprintf("conv%d", f.seq)
		}
		f.convs[id] = append(f.convs[id], map[string]any{"pending": str(args["prompt"])})
		return map[string]any{"success": true, "conversation_id": id, "from_seq": float64(len(f.convs[id]) * 10)}, nil
	case "agent_delete":
		f.deletes = append(f.deletes, args)
		return map[string]any{"success": true}, nil
	case "agent_stop":
		f.stopped = append(f.stopped, str(args["conversation_id"]))
		id := str(args["conversation_id"])
		if f.stopCuts {
			f.convs[id] = append(f.convs[id], map[string]any{"interrupted": true})
		} else {
			f.convs[id] = append(f.convs[id], map[string]any{"stopped": true})
		}
		return map[string]any{"success": true}, nil
	case "agent_conversation":
		id := str(args["conversation_id"])
		list := f.convs[id]
		if len(list) == 0 {
			return map[string]any{"success": true, "events": []any{}}, nil
		}
		last := list[len(list)-1]
		if last["interrupted"] == true {
			// The node's service stopped during the turn (cut).
			f.convs[id] = list[:len(list)-1]
			return map[string]any{"success": true, "events": []any{map[string]any{"seq": 9000, "type": "done", "stopped": true,
				"error": "Interrupted: the node's Coding Agents service stopped. Send a message to continue."}}}, nil
		}
		if last["stopped"] == true {
			f.convs[id] = list[:len(list)-1]
			return map[string]any{"success": true, "events": []any{map[string]any{"seq": 9000, "type": "done", "stopped": true}}}, nil
		}
		if p, ok := last["pending"].(string); ok {
			if f.hold {
				select {
				case <-f.release:
				default:
					if f.held != nil {
						return map[string]any{"success": true, "events": f.held}, nil
					}
					return map[string]any{"success": true, "events": []any{map[string]any{"seq": 1, "type": "tool", "kind": "shell", "name": "Bash", "input": "npm test"}}}, nil
				}
			}
			f.convs[id] = list[:len(list)-1]
			text, errText := f.reply(p)
			done := map[string]any{"seq": 3, "type": "done"}
			if errText != "" {
				done["error"] = errText
			}
			return map[string]any{"success": true, "events": []any{
				map[string]any{"seq": 1, "type": "tool", "kind": "shell", "name": "Bash", "input": "ls"},
				map[string]any{"seq": 2, "type": "text", "text": text}, done}}, nil
		}
		return map[string]any{"success": true, "events": []any{}}, nil
	}
	return map[string]any{"success": false, "error": "unknown method " + method}, nil
}

func (f *fakeAgents) promptCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.prompts)
}

func (f *fakeAgents) lastPrompt() string {
	f.mu.Lock()
	defer f.mu.Unlock()
	if len(f.prompts) == 0 {
		return ""
	}
	return f.prompts[len(f.prompts)-1]
}

func teamOn(t *testing.T, url string, nodes TeamNodes) *TeamChat {
	t.Helper()
	nc := dial(t, url)
	tc := &TeamChat{Connect: func() (*nats.Conn, error) { return nc, nil }, Nodes: nodes, Key: []byte("k-k-k-k-k-k-k-k-k-k-k-k-k-k-k-k"),
		Dir: t.TempDir(), Backups: filepath.Join(t.TempDir(), "backups"), poll: 20 * time.Millisecond,
		backoffs: []time.Duration{20 * time.Millisecond},
		// The wake-rule tests were written for channels that wake on a mention.
		channelReply: "mention"}
	return tc
}

func teamHost(t *testing.T, tc *TeamChat) (*Host, apptransport.Binding, apptransport.Binding) {
	t.Helper()
	spec := map[string]deployments.AppSpec{"team-chat": {Hosted: "team-chat", Scope: "team-chat", Intent: deployments.Running}}
	store := storeWith(t, spec)
	if _, err := store.Put(otherFleet, "general-team", 0, deployments.Spec{Release: deployments.Release{URL: "https://example.test/r.tar.gz", SHA256: releaseOK},
		Apps: spec}); err != nil {
		t.Fatal(err)
	}
	h := NewHost(store)
	h.Register("team-chat", tc)
	mine, _ := Binding(fleetID, "general-team", "team-chat", "team-chat")
	theirs, _ := Binding(otherFleet, "general-team", "team-chat", "team-chat")
	return h, mine, theirs
}

// settle bounds a wait for something that must happen. Waits poll often, so
// a fast machine does not wait longer; a slow shared CI runner gets time.
const settle = 30 * time.Second

func eventually(t *testing.T, what string, ok func() bool) {
	t.Helper()
	deadline := time.Now().Add(settle)
	for !ok() {
		if time.Now().After(deadline) {
			t.Fatal("timed out waiting for " + what)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

func makeAgent(t *testing.T, h *Host, b apptransport.Binding, name, node, runtime string, extra map[string]any) string {
	t.Helper()
	spec := map[string]any{"name": name, "node_id": node, "runtime": runtime, "description": name + " does things"}
	for k, v := range extra {
		spec[k] = v
	}
	out := call(t, h, b, "agent_create", map[string]any{"spec": spec})
	return out["agent"].(map[string]any)["mid"].(string)
}

func msgs(t *testing.T, h *Host, b apptransport.Binding, cid, root string) []map[string]any {
	t.Helper()
	out := call(t, h, b, "messages", map[string]any{"cid": cid, "root": root})
	var list []map[string]any
	for _, m := range out["messages"].([]any) {
		list = append(list, m.(map[string]any))
	}
	return list
}

func lastFrom(list []map[string]any, from string) map[string]any {
	for i := len(list) - 1; i >= 0; i-- {
		if list[i]["from"] == from {
			return list[i]
		}
	}
	return nil
}

func TestASpaceStartsWithGeneralAndKeepsItsConversationsPerFleet(t *testing.T) {
	url := jetStream(t)
	tc := teamOn(t, url, newFakeAgents())
	h, mine, theirs := teamHost(t, tc)
	space := call(t, h, mine, "space_get", map[string]any{})
	convs := space["conversations"].([]any)
	if len(convs) != 1 || convs[0].(map[string]any)["name"] != "general" || space["subject"] != "fleet."+fleetID+".apps.team-chat.events" {
		t.Fatalf("%v", space)
	}
	call(t, h, mine, "conv_create", map[string]any{"kind": "channel", "name": "Docs"})
	call(t, h, mine, "conv_create", map[string]any{"kind": "channel", "name": "secret", "private": true})
	if e := refused(t, h, mine, "conv_create", map[string]any{"kind": "channel", "name": "docs"}); !strings.Contains(e, "exists") {
		t.Fatal(e)
	}
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "hello"})
	// Another Fleet sees only its own space.
	other := call(t, h, theirs, "space_get", map[string]any{})
	if len(other["conversations"].([]any)) != 1 || len(msgs(t, h, theirs, "general", "")) != 0 {
		t.Fatalf("%v", other)
	}
	// A new service on the same bucket (a controller restart) has it all.
	tc2 := teamOn(t, url, newFakeAgents())
	h2, mine2, _ := teamHost(t, tc2)
	again := call(t, h2, mine2, "space_get", map[string]any{})
	if len(again["conversations"].([]any)) != 3 || msgs(t, h2, mine2, "general", "")[0]["text"] != "hello" {
		t.Fatalf("%v", again)
	}
	if e := refused(t, h2, mine2, "conv_leave", map[string]any{"cid": "general"}); !strings.Contains(e, "cannot be left") {
		t.Fatal(e)
	}
}

func TestCreatingAnAgentChecksItsRuntimeAndFolder(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	tc := teamOn(t, url, nodes)
	h, mine, _ := teamHost(t, tc)
	if e := refused(t, h, mine, "agent_create", map[string]any{"spec": map[string]any{"name": "G", "node_id": "n_mac", "runtime": "gemini"}}); !strings.Contains(e, "not signed in") {
		t.Fatal(e)
	}
	if e := refused(t, h, mine, "agent_create", map[string]any{"spec": map[string]any{"name": "C", "node_id": "n_mac", "runtime": "cursor"}}); !strings.Contains(e, "not installed") {
		t.Fatal(e)
	}
	nodes.online["n_mac"] = false
	if e := refused(t, h, mine, "agent_create", map[string]any{"spec": map[string]any{"name": "W", "node_id": "n_mac", "runtime": "claude"}}); !strings.Contains(e, "offline") {
		t.Fatal(e)
	}
	nodes.online["n_mac"] = true
	// Default folders: under the home on a machine, /workspace on the Workspace.
	dry := call(t, h, mine, "agent_create", map[string]any{"spec": map[string]any{"name": "Writer", "node_id": "n_mac", "runtime": "claude", "dry_run": true}})
	if dry["folder"] != "/home/me/PantheonAgents/writer" || dry["warning"] != "" {
		t.Fatalf("%v", dry)
	}
	ws := call(t, h, mine, "agent_create", map[string]any{"spec": map[string]any{"name": "Ops", "node_id": "n_ws", "runtime": "codex"}})
	if ws["agent"].(map[string]any)["folder"] != "/workspace/agents/ops" {
		t.Fatalf("%v", ws)
	}
	// A home folder: warned for a private agent, refused for a shared one.
	home := call(t, h, mine, "agent_create", map[string]any{"spec": map[string]any{"name": "Home", "node_id": "n_mac", "runtime": "claude", "folder": "/home/me"}})
	if !strings.Contains(fmt.Sprint(home["warning"]), "home folder") {
		t.Fatalf("%v", home)
	}
	if e := refused(t, h, mine, "agent_create", map[string]any{"spec": map[string]any{"name": "Shared", "node_id": "n_mac", "runtime": "claude", "folder": "/", "access": "everyone"}}); !strings.Contains(e, "shared agent") {
		t.Fatal(e)
	}
	if e := refused(t, h, mine, "agent_create", map[string]any{"spec": map[string]any{"name": "Ops", "node_id": "n_mac", "runtime": "claude"}}); !strings.Contains(e, "taken") {
		t.Fatal(e)
	}
	if !strings.Contains(str(nodes.setups[len(nodes.setups)-1]["agent_md"]), "{{TEAM}} inbox") {
		t.Fatal("AGENT.md names the tool")
	}
	space := call(t, h, mine, "space_get", map[string]any{})
	status := space["agent_status"].(map[string]any)[ws["agent"].(map[string]any)["mid"].(string)].(map[string]any)
	if status["state"] != "ready" {
		t.Fatalf("%v", status)
	}
}

// Wake rules: a DM, a mention, a followed thread, an "all" channel; an
// unaddressed message wakes no one.
func TestWakeRules(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	nodes.hold = true // turns stay running: what is queued is visible
	tc := teamOn(t, url, nodes)
	h, mine, _ := teamHost(t, tc)
	writer := makeAgent(t, h, mine, "Writer", "n_mac", "claude", nil)
	coder := makeAgent(t, h, mine, "Coder", "n_ws", "codex", nil)
	ch := call(t, h, mine, "conv_create", map[string]any{"kind": "channel", "name": "docs", "members": []string{writer, coder}})["conversation"].(map[string]any)["cid"].(string)

	call(t, h, mine, "post", map[string]any{"cid": ch, "text": "nobody in particular"})
	time.Sleep(100 * time.Millisecond)
	if nodes.promptCount() != 0 {
		t.Fatal("an unaddressed message woke an agent")
	}
	m := call(t, h, mine, "post", map[string]any{"cid": ch, "text": "@writer please draft"})["message"].(map[string]any)
	eventually(t, "writer's turn", func() bool { return nodes.promptCount() == 1 })
	if p := nodes.lastPrompt(); !strings.Contains(p, "@writer please draft") || !strings.Contains(p, "#docs") || !strings.Contains(p, "nobody in particular") {
		t.Fatalf("turn input: %s", p)
	}
	if nodes.sends[0]["agent"] != "claude" || nodes.sends[0]["cwd"] != "/home/me/PantheonAgents/writer" {
		t.Fatalf("%v", nodes.sends[0])
	}
	// A reply in the thread writer was mentioned in wakes it (queued: it is busy).
	call(t, h, mine, "post", map[string]any{"cid": ch, "text": "also the intro", "root": m["id"]})
	time.Sleep(50 * time.Millisecond)
	space := call(t, h, mine, "space_get", map[string]any{})
	if q := space["agent_status"].(map[string]any)[writer].(map[string]any)["queue"]; q != float64(1) {
		t.Fatalf("writer's queue: %v", q)
	}
	if nodes.promptCount() != 1 {
		t.Fatal("coder was woken by a thread it does not follow")
	}
	// agent_reply all: every member agent.
	call(t, h, mine, "conv_update", map[string]any{"cid": ch, "agent_reply": "all"})
	call(t, h, mine, "post", map[string]any{"cid": ch, "text": "status, anyone?"})
	eventually(t, "coder's turn", func() bool { return nodes.promptCount() == 2 })
	// An agent's message in a thread or an "all" channel wakes no other
	// agent (only a DM or a mention does).
	before := nodes.promptCount()
	queued := call(t, h, mine, "space_get", map[string]any{})["agent_status"].(map[string]any)[writer].(map[string]any)["queue"]
	ctok := tc.agentToken(fleetID, coder)
	if r := tc.asTurn(context.Background(), fleetID, agentRequest{MID: coder, Token: ctok, Op: "post", Args: []string{"docs"}, Text: "noted"}); r.Code != 0 {
		t.Fatalf("%v", r)
	}
	if r := tc.asTurn(context.Background(), fleetID, agentRequest{MID: coder, Token: ctok, Op: "reply", Args: []string{m["id"].(string)}, Text: "noted too"}); r.Code != 0 {
		t.Fatalf("%v", r)
	}
	time.Sleep(50 * time.Millisecond)
	if q := call(t, h, mine, "space_get", map[string]any{})["agent_status"].(map[string]any)[writer].(map[string]any)["queue"]; q != queued || nodes.promptCount() != before {
		t.Fatalf("an agent's note woke another agent: queue %v", q)
	}
	// A DM.
	call(t, h, mine, "conv_update", map[string]any{"cid": ch, "agent_reply": "mention"})
	dm := call(t, h, mine, "conv_create", map[string]any{"kind": "dm", "members": []string{coder}})["conversation"].(map[string]any)["cid"].(string)
	call(t, h, mine, "post", map[string]any{"cid": dm, "text": "psst"})
	space = call(t, h, mine, "space_get", map[string]any{})
	if q := space["agent_status"].(map[string]any)[coder].(map[string]any)["queue"]; q != float64(1) {
		t.Fatalf("coder's queue: %v", q)
	}
	// A mention in a public channel adds the agent.
	pub := call(t, h, mine, "conv_create", map[string]any{"kind": "channel", "name": "random"})["conversation"].(map[string]any)["cid"].(string)
	call(t, h, mine, "post", map[string]any{"cid": pub, "text": "@coder look"})
	space = call(t, h, mine, "space_get", map[string]any{})
	for _, c := range space["conversations"].([]any) {
		c := c.(map[string]any)
		if c["cid"] == pub && !strings.Contains(fmt.Sprint(c["members"]), coder) {
			t.Fatalf("%v", c)
		}
	}
}

// Messages sent while an agent works reach it once: through inbox in that
// turn, or in the next turn. The queue survives a restart.
func TestQueueDurabilityAndInboxNoneTwice(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	nodes.hold = true
	tc := teamOn(t, url, nodes)
	h, mine, _ := teamHost(t, tc)
	writer := makeAgent(t, h, mine, "Writer", "n_mac", "claude", nil)
	dm := call(t, h, mine, "conv_create", map[string]any{"kind": "dm", "members": []string{writer}})["conversation"].(map[string]any)["cid"].(string)
	call(t, h, mine, "post", map[string]any{"cid": dm, "text": "one"})
	eventually(t, "the first turn", func() bool { return nodes.promptCount() == 1 })
	for _, text := range []string{"two", "three", "four"} {
		call(t, h, mine, "post", map[string]any{"cid": dm, "text": text})
	}
	// The running turn takes two of them through inbox...
	token := tc.agentToken(fleetID, writer)
	in := tc.asTurn(context.Background(), fleetID, agentRequest{MID: writer, Token: token, Op: "inbox"})
	if in.Code != 0 || !strings.Contains(in.Text, "two") || !strings.Contains(in.Text, "four") {
		t.Fatalf("%v", in)
	}
	if again := tc.asTurn(context.Background(), fleetID, agentRequest{MID: writer, Token: token, Op: "inbox"}); !strings.Contains(again.Text, "Nothing new") {
		t.Fatalf("%v", again)
	}
	call(t, h, mine, "post", map[string]any{"cid": dm, "text": "five"})
	// A controller restart in the middle: the new service resumes.
	tc.Close()
	tc2 := teamOn(t, url, nodes)
	h2, mine2, _ := teamHost(t, tc2)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go tc2.Run(ctx)
	// Ending the first turn: the old service's watcher and the new one's.
	nodes.release <- struct{}{}
	eventually(t, "the next turn", func() bool { return nodes.promptCount() == 2 })
	p := nodes.lastPrompt()
	if !strings.Contains(p, "five") || strings.Contains(p, "two") || strings.Contains(p, "four") {
		t.Fatalf("second turn input: %s", p)
	}
	nodes.release <- struct{}{}
	eventually(t, "the replies", func() bool {
		n := 0
		for _, m := range msgs(t, h2, mine2, dm, "") {
			if m["from"] == writer {
				n++
			}
		}
		return n >= 2
	})
	// Bad identities are refused.
	if r := tc2.asTurn(context.Background(), fleetID, agentRequest{MID: writer, Token: "nope", Op: "inbox"}); r.Code == 0 {
		t.Fatal("a bad token was taken")
	}
	if r := tc2.asTurn(context.Background(), otherFleet, agentRequest{MID: writer, Token: token, Op: "inbox"}); r.Code == 0 {
		t.Fatal("a token of another Fleet was taken")
	}
}

func TestTheFinalTextIsPostedInTheThreadThatWokeTheAgent(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	nodes.reply = func(string) (string, string) { return "Here are the notes.", "" }
	tc := teamOn(t, url, nodes)
	h, mine, _ := teamHost(t, tc)
	writer := makeAgent(t, h, mine, "Writer", "n_mac", "claude", map[string]any{"model": "sonnet"})
	root := call(t, h, mine, "post", map[string]any{"cid": "general", "text": "Release notes"})["message"].(map[string]any)["id"].(string)
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "@writer draft them", "root": root})
	eventually(t, "the reply", func() bool { return lastFrom(msgs(t, h, mine, "general", root), writer) != nil })
	reply := lastFrom(msgs(t, h, mine, "general", root), writer)
	if reply["text"] != "Here are the notes." || reply["root"] != root || reply["runtime"] != "claude" || reply["model"] != "sonnet" {
		t.Fatalf("%v", reply)
	}
	top := msgs(t, h, mine, "general", "")
	if top[len(top)-1]["reply_count"] != float64(2) {
		t.Fatalf("%v", top)
	}
	// An agent that posted where it was woken gets nothing posted for it.
	nodes.reply = func(string) (string, string) { return "final words", "" }
	before := nodes.promptCount()
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "@writer again", "root": root})
	eventually(t, "a turn", func() bool { return nodes.promptCount() > before })
	eventually(t, "the second reply", func() bool {
		return lastFrom(msgs(t, h, mine, "general", root), writer)["text"] == "final words"
	})
}

// Edit and delete: folded for readers; the agent woken by the message gets
// the change in its next turn.
func TestEditAndDeleteFold(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	tc := teamOn(t, url, nodes)
	h, mine, _ := teamHost(t, tc)
	writer := makeAgent(t, h, mine, "Writer", "n_mac", "claude", nil)
	m := call(t, h, mine, "post", map[string]any{"cid": "general", "text": "@writer use tabs"})["message"].(map[string]any)
	eventually(t, "the first turn", func() bool { return nodes.promptCount() == 1 })
	eventually(t, "the reply", func() bool { return lastFrom(msgs(t, h, mine, "general", ""), writer) != nil })
	edited := call(t, h, mine, "edit", map[string]any{"id": m["id"], "text": "@writer use spaces"})["message"].(map[string]any)
	if edited["text"] != "@writer use spaces" || edited["edited_at"] == nil {
		t.Fatalf("%v", edited)
	}
	eventually(t, "the edit's turn", func() bool { return nodes.promptCount() == 2 })
	if p := nodes.lastPrompt(); !strings.Contains(p, "edited message "+m["id"].(string)) || !strings.Contains(p, "use spaces") {
		t.Fatalf("%s", p)
	}
	reply := lastFrom(msgs(t, h, mine, "general", ""), writer)
	if e := refused(t, h, mine, "edit", map[string]any{"id": reply["id"], "text": "mine now"}); !strings.Contains(e, "your own") {
		t.Fatal(e)
	}
	call(t, h, mine, "delete", map[string]any{"id": m["id"]})
	var got map[string]any
	for _, x := range msgs(t, h, mine, "general", "") {
		if x["id"] == m["id"] {
			got = x
		}
	}
	if got["deleted"] != true || got["text"] != "" {
		t.Fatalf("%v", got)
	}
	// A new service reads the same folded history from the stream.
	tc2 := teamOn(t, url, nodes)
	h2, mine2, _ := teamHost(t, tc2)
	for _, x := range msgs(t, h2, mine2, "general", "") {
		if x["id"] == m["id"] && x["deleted"] != true {
			t.Fatalf("%v", x)
		}
	}
	// A delete wakes no one.
	time.Sleep(150 * time.Millisecond)
	if nodes.promptCount() != 2 {
		t.Fatal("a delete woke an agent")
	}
}

func TestAFailedTurnSaysWhyKeepsTheMessageAndRetries(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	nodes.reply = func(string) (string, string) {
		return "", "Claude Code is not signed in. Run claude and log in."
	}
	tc := teamOn(t, url, nodes)
	h, mine, _ := teamHost(t, tc)
	writer := makeAgent(t, h, mine, "Writer", "n_mac", "claude", nil)
	dm := call(t, h, mine, "conv_create", map[string]any{"kind": "dm", "members": []string{writer}})["conversation"].(map[string]any)["cid"].(string)
	call(t, h, mine, "post", map[string]any{"cid": dm, "text": "hi"})
	eventually(t, "the failure line", func() bool { return lastFrom(msgs(t, h, mine, dm, ""), "system") != nil })
	line := lastFrom(msgs(t, h, mine, dm, ""), "system")
	if !strings.Contains(line["text"].(string), "Writer could not answer: Claude Code is not signed in on Node n_mac") ||
		!strings.Contains(line["text"].(string), "Sign in") || line["action"] != "retry" || line["about"] != writer {
		t.Fatalf("%v", line)
	}
	status := call(t, h, mine, "space_get", map[string]any{})["agent_status"].(map[string]any)[writer].(map[string]any)
	if status["state"] != "attention" || status["queue"] != float64(1) || status["cid"] != dm {
		t.Fatalf("%v", status)
	}
	time.Sleep(100 * time.Millisecond)
	if nodes.promptCount() != 1 {
		t.Fatal("a failed agent was retried without the owner")
	}
	// A message that comes while it waits for Retry waits too, and the status says so under it (not only
	// under the message whose turn failed).
	later := call(t, h, mine, "post", map[string]any{"cid": dm, "text": "are you there?"})["message"].(map[string]any)
	eventually(t, "the second wait", func() bool {
		s := call(t, h, mine, "space_get", map[string]any{})["agent_status"].(map[string]any)[writer].(map[string]any)
		return s["state"] == "attention" && s["queue"] == float64(2) && s["cid"] == dm && s["since"] == later["at"]
	})
	if nodes.promptCount() != 1 {
		t.Fatal("a message woke an agent that waits for Retry")
	}
	nodes.reply = func(string) (string, string) { return "Hello!", "" }
	call(t, h, mine, "agent_control", map[string]any{"mid": writer, "action": "retry"})
	eventually(t, "the answer", func() bool { return lastFrom(msgs(t, h, mine, dm, ""), writer) != nil })
	// The two messages, the failure line, one answer to both.
	if n := len(msgs(t, h, mine, dm, "")); n != 4 {
		t.Fatalf("%d messages", n)
	}
}

// Guards: the per-agent turn limit pauses an agent with a visible reason;
// agent chains stop at the hop limit with a system line; an overlong turn
// is stopped.
func TestGuards(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	tc := teamOn(t, url, nodes)
	h, mine, _ := teamHost(t, tc)
	call(t, h, mine, "space_update", map[string]any{"settings": map[string]any{"turns_per_agent_hour": 2, "hop_limit": 3}})
	writer := makeAgent(t, h, mine, "Writer", "n_mac", "claude", nil)
	dm := call(t, h, mine, "conv_create", map[string]any{"kind": "dm", "members": []string{writer}})["conversation"].(map[string]any)["cid"].(string)
	for i := 0; i < 2; i++ {
		call(t, h, mine, "post", map[string]any{"cid": dm, "text": fmt.Sprintf("m%d", i)})
		eventually(t, "a turn", func() bool { return nodes.promptCount() == i+1 })
		eventually(t, "a reply", func() bool { return len(msgs(t, h, mine, dm, "")) == 2*(i+1) })
	}
	call(t, h, mine, "post", map[string]any{"cid": dm, "text": "m2"})
	eventually(t, "the pause line", func() bool { return lastFrom(msgs(t, h, mine, dm, ""), "system") != nil })
	if l := lastFrom(msgs(t, h, mine, dm, ""), "system"); !strings.Contains(l["text"].(string), "limit of 2 turns an hour") {
		t.Fatalf("%v", l)
	}
	space := call(t, h, mine, "space_get", map[string]any{})
	if s := space["agent_status"].(map[string]any)[writer].(map[string]any); s["state"] != "attention" || !strings.Contains(fmt.Sprint(s["reason"]), "limit") {
		t.Fatalf("%v", s)
	}
	if u := space["usage"].(map[string]any); u["turns_last_hour"].(map[string]any)[writer] != float64(2) {
		t.Fatalf("%v", u)
	}
	if nodes.promptCount() != 2 {
		t.Fatal("a turn started past the limit")
	}

	// Two agents mentioning each other: the chain stops at hop 3.
	call(t, h, mine, "space_update", map[string]any{"settings": map[string]any{"turns_per_agent_hour": 60}})
	nodes.reply = func(p string) (string, string) {
		if strings.Contains(p, "You are @ping") {
			return "@pong over", ""
		}
		return "@ping over", ""
	}
	makeAgent(t, h, mine, "Ping", "n_mac", "claude", nil)
	makeAgent(t, h, mine, "Pong", "n_ws", "codex", nil)
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "@ping start"})
	eventually(t, "the hop line", func() bool {
		l := lastFrom(msgs(t, h, mine, "general", ""), "system")
		return l != nil && strings.Contains(l["text"].(string), "after 3 hops")
	})
	agentMsgs := 0
	for _, m := range msgs(t, h, mine, "general", "") {
		if m["from"] != tcOwner && m["from"] != "system" {
			agentMsgs++
		}
	}
	if agentMsgs != 3 {
		t.Fatalf("%d agent messages in the chain", agentMsgs)
	}

	// A turn over the time limit is stopped.
	call(t, h, mine, "space_update", map[string]any{"settings": map[string]any{"turn_max_minutes": 1}})
	nodes.hold = true
	clock := time.Now()
	var mu sync.Mutex
	tc.now = func() time.Time { mu.Lock(); defer mu.Unlock(); return clock }
	before := nodes.promptCount()
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "@ping long job"})
	eventually(t, "the long turn", func() bool { return nodes.promptCount() > before })
	mu.Lock()
	clock = clock.Add(2 * time.Minute)
	mu.Unlock()
	eventually(t, "the timeout line", func() bool {
		l := lastFrom(msgs(t, h, mine, "general", ""), "system")
		return l != nil && strings.Contains(l["text"].(string), "stopped after 1 minutes")
	})
}

func TestStopTurnAndResets(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	nodes.hold = true
	tc := teamOn(t, url, nodes)
	h, mine, _ := teamHost(t, tc)
	writer := makeAgent(t, h, mine, "Writer", "n_mac", "claude", nil)
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "@writer go"})
	eventually(t, "the turn", func() bool {
		live := call(t, h, mine, "agent_live", map[string]any{"mid": writer})
		return live["running"] == true && live["line"] == "Running tests"
	})
	live := call(t, h, mine, "agent_live", map[string]any{"mid": writer})
	if live["stream_subject"] != "fleet."+fleetID+".apps.pantheon.stream.coding_conv1" {
		t.Fatalf("%v", live)
	}
	if e := refused(t, h, mine, "agent_control", map[string]any{"mid": writer, "action": "reset_session"}); !strings.Contains(e, "stop its turn") {
		t.Fatal(e)
	}
	call(t, h, mine, "agent_control", map[string]any{"mid": writer, "action": "stop_turn"})
	eventually(t, "ready", func() bool {
		s := call(t, h, mine, "space_get", map[string]any{})["agent_status"].(map[string]any)[writer].(map[string]any)
		return s["state"] == "ready"
	})
	if lastFrom(msgs(t, h, mine, "general", ""), writer) != nil {
		t.Fatal("a stopped turn posted")
	}
	call(t, h, mine, "agent_control", map[string]any{"mid": writer, "action": "reset_session"})
	if e := refused(t, h, mine, "agent_control", map[string]any{"mid": writer, "action": "reset_full", "confirm": "/tmp"}); !strings.Contains(e, "PantheonAgents/writer") {
		t.Fatal(e)
	}
	call(t, h, mine, "agent_control", map[string]any{"mid": writer, "action": "reset_full", "confirm": "/home/me/PantheonAgents/writer"})
	if nodes.setups[len(nodes.setups)-1]["reset"] != "full" {
		t.Fatalf("%v", nodes.setups)
	}
	nodes.hold = false
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "@writer fresh"})
	eventually(t, "a new session", func() bool { return nodes.promptCount() == 2 })
	if nodes.sends[1]["conversation_id"] != nil || !strings.Contains(nodes.lastPrompt(), "fresh session") {
		t.Fatalf("%v", nodes.sends[1])
	}
}

func TestOfflineAgentsWaitAndAnswerWhenTheirNodeIsBack(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	tc := teamOn(t, url, nodes)
	tc.tick = 30 * time.Millisecond
	h, mine, _ := teamHost(t, tc)
	writer := makeAgent(t, h, mine, "Writer", "n_mac", "claude", nil)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go tc.Run(ctx)
	nodes.mu.Lock()
	nodes.online["n_mac"] = false
	nodes.mu.Unlock()
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "@writer are you there"})
	eventually(t, "offline", func() bool {
		s := call(t, h, mine, "space_get", map[string]any{})["agent_status"].(map[string]any)[writer].(map[string]any)
		return s["state"] == "offline" && s["queue"] == float64(1)
	})
	nodes.mu.Lock()
	nodes.online["n_mac"] = true
	nodes.mu.Unlock()
	eventually(t, "the answer", func() bool { return lastFrom(msgs(t, h, mine, "general", ""), writer) != nil })
}

// A node that stopped (its record gone) or that nothing answers for shows
// Offline at once, by its name, and its queue is answered when it is back.
func TestUnreachableOrGoneNodesShowOfflineAndAnswerWhenBack(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	nodes.gone, nodes.deaf = map[string]bool{}, map[string]bool{}
	nodes.seen = map[string]time.Time{"n_mac": time.Unix(1000, 0)}
	tc := teamOn(t, url, nodes)
	tc.tick = 30 * time.Millisecond
	h, mine, _ := teamHost(t, tc)
	writer := makeAgent(t, h, mine, "Writer", "n_mac", "claude", nil)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go tc.Run(ctx)
	status := func() map[string]any {
		return call(t, h, mine, "space_get", map[string]any{})["agent_status"].(map[string]any)[writer].(map[string]any)
	}
	set := func(f func()) { nodes.mu.Lock(); f(); nodes.mu.Unlock() }

	// Gone: offline by the name it had.
	set(func() { nodes.gone["n_mac"] = true })
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "@writer one"})
	eventually(t, "offline (gone)", func() bool {
		s := status()
		return s["state"] == "offline" && s["reason"] == "Node n_mac is offline"
	})
	set(func() { nodes.gone["n_mac"] = false; nodes.seen["n_mac"] = time.Unix(1010, 0) })
	eventually(t, "the first answer", func() bool {
		return lastFrom(msgs(t, h, mine, "general", ""), writer) != nil && status()["state"] == "ready"
	})

	// Deaf: online by its record, nothing answers: offline until a newer heartbeat.
	set(func() { nodes.deaf["n_mac"] = true })
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "@writer two"})
	eventually(t, "offline (deaf)", func() bool { return status()["state"] == "offline" })
	set(func() { nodes.deaf["n_mac"] = false })
	time.Sleep(200 * time.Millisecond) // sweeps with the same heartbeat: still offline
	if s := status(); s["state"] != "offline" || s["queue"] != float64(1) {
		t.Fatalf("%v", s)
	}
	set(func() { nodes.seen["n_mac"] = time.Unix(1020, 0) })
	eventually(t, "the second answer", func() bool {
		return len(msgs(t, h, mine, "general", "")) >= 4 && status()["queue"] == float64(0) && status()["state"] == "ready"
	})
}

// An agent whose model source changed cannot resume its session: a new one
// starts by itself.
func TestModelSourceChangeStartsANewSession(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	tc := teamOn(t, url, nodes)
	h, mine, _ := teamHost(t, tc)
	coder := makeAgent(t, h, mine, "Coder", "n_mac", "codex", nil)
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "@coder one"})
	eventually(t, "the first answer", func() bool { return lastFrom(msgs(t, h, mine, "general", ""), coder) != nil })
	eventually(t, "ready", func() bool {
		return call(t, h, mine, "space_get", map[string]any{})["agent_status"].(map[string]any)[coder].(map[string]any)["state"] == "ready"
	})
	nodes.mu.Lock()
	nodes.resume = "PantheonOS models: thread/resume failed: This chat uses openai, but your current provider is pantheon. Switch to openai to continue."
	nodes.mu.Unlock()
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "@coder two"})
	eventually(t, "a new session", func() bool { return nodes.promptCount() == 2 })
	if nodes.sends[1]["conversation_id"] != nil || !strings.Contains(nodes.lastPrompt(), "fresh session") {
		t.Fatalf("%v", nodes.sends[1])
	}
	// The same refusal at the end of a turn (the node took the message).
	eventually(t, "ready again", func() bool {
		return call(t, h, mine, "space_get", map[string]any{})["agent_status"].(map[string]any)[coder].(map[string]any)["state"] == "ready"
	})
	nodes.mu.Lock()
	nodes.resume = ""
	nodes.reply = func(p string) (string, string) {
		if strings.Contains(p, "fresh session") {
			return "Done.", ""
		}
		return "", "thread/resume failed: This chat uses openai, but your current provider is pantheon."
	}
	nodes.mu.Unlock()
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "@coder three"})
	eventually(t, "another new session", func() bool { return nodes.promptCount() == 4 })
	if nodes.sends[3]["conversation_id"] != nil || !strings.Contains(nodes.lastPrompt(), "@coder three") {
		t.Fatalf("%v", nodes.sends[3])
	}
	eventually(t, "answered", func() bool {
		s := call(t, h, mine, "space_get", map[string]any{})["agent_status"].(map[string]any)[coder].(map[string]any)
		return s["state"] == "ready" && s["queue"] == float64(0)
	})
}

func TestFailureLinesArePlainWords(t *testing.T) {
	m := &tcMember{Handle: "writer", Runtime: "claude", NodeID: "n_1316bc635ce442f489c5", Folder: "/Users/me/agents/writer", Model: "haiku"}
	mac := TeamNode{ID: m.NodeID, Name: "Weizes-MacBook-Pro.local", Kind: "machine"}
	for raw, want := range map[string]string{
		"API Error: 502 Bad Gateway":                         "the model service had a temporary problem",
		"HTTP 503 Service Unavailable":                       "the model service had a temporary problem",
		"Error: status 429 Too Many Requests":                "the model service is limiting requests right now",
		"API Error: 401 {\"type\":\"authentication_error\"}": "Claude Code is not signed in on Weizes MacBook Pro",
		"Invalid API key · Please run /login":                "Claude Code is not signed in on Weizes MacBook Pro",
		"HTTP 402: PantheonOS budget exhausted":              "its model budget is used up (on PantheonOS models, models and Cloud Workspace compute share the account's monthly budget: Settings → Usage)",
		"model_not_found: claude-x":                          "the model haiku is not available",
		"prompt is too long: 250000 tokens > 200000 maximum": "its conversation got too long for the model",
		"nats: no responders available for request":          "Weizes MacBook Pro did not answer",
		"connect ECONNREFUSED 127.0.0.1:443":                 "Weizes MacBook Pro could not reach the model service",
		"session is gone":                                    "its session on Weizes MacBook Pro ended unexpectedly",
		"exec: claude: executable file not found in $PATH":   "Claude Code is not installed on Weizes MacBook Pro",
		"something odd at 0x1f":                              "its turn failed on Weizes MacBook Pro",
		"Could not start Claude Code on PantheonOS models: Sign in to PantheonOS on this computer to use PantheonOS models": "Claude Code cannot use PantheonOS models on Weizes MacBook Pro yet",
		// The pantheon command without an account: its fix is Coding Agents' "PantheonOS on", not a Sign in.
		"Could not start Pantheon Agent: not signed in: run pantheon login":                                 "Claude Code cannot use PantheonOS models on Weizes MacBook Pro yet",
		`thread/resume failed: This chat uses openai, but your current provider is pantheon. (code -32600)`: "its session was made with other models than it now uses",
	} {
		reason, fix, _ := explain(m, mac, raw)
		if reason != want || fix == "" || strings.Contains(reason+fix, "n_") || strings.Contains(reason+fix, ".local") {
			t.Errorf("%q: %q %q", raw, reason, fix)
		}
	}
	if _, fix, _ := explain(m, mac, "Could not start Pantheon Agent: not signed in: run pantheon login"); !strings.Contains(fix, `"PantheonOS on"`) {
		t.Errorf("the pantheon command's fix: %q", fix)
	}
	if got := nodeLabel(TeamNode{ID: "n_x", Kind: "sandbox", Name: "workspace-abc"}, "n_x"); got != "your Cloud Workspace" {
		t.Error(got)
	}
	if got := nodeLabel(TeamNode{ID: "n_x"}, "n_x"); got != "its computer" {
		t.Error(got)
	}
	// A node whose record is gone is named by what the agent's record keeps.
	ws := &tcMember{Handle: "pan", Runtime: "pantheon", NodeID: "n_ws", NodeName: "workspace-1", NodeKind: "sandbox"}
	if reason, _, _ := explain(ws, TeamNode{ID: "n_ws"}, "no responders"); reason != "your Cloud Workspace did not answer" {
		t.Error(reason)
	}
}

func TestAgentToolsPostReplyDMReadJoinAndFiles(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	nodes.hold = true
	tc := teamOn(t, url, nodes)
	h, mine, _ := teamHost(t, tc)
	writer := makeAgent(t, h, mine, "Writer", "n_mac", "claude", nil)
	makeAgent(t, h, mine, "Coder", "n_ws", "codex", nil)
	pub := call(t, h, mine, "conv_create", map[string]any{"kind": "channel", "name": "dev"})["conversation"].(map[string]any)["cid"].(string)
	call(t, h, mine, "conv_create", map[string]any{"kind": "channel", "name": "hidden", "private": true})
	// An image in a DM reaches the agent's folder with its turn.
	raw := []byte("\x89PNG fake image bytes")
	up := call(t, h, mine, "file_put", map[string]any{"name": "../shot.png", "mime": "image/png", "data": base64.StdEncoding.EncodeToString(raw), "final": true})
	file := up["file"].(map[string]any)
	if file["name"] != "shot.png" || file["size"] != float64(len(raw)) {
		t.Fatalf("%v", file)
	}
	got := call(t, h, mine, "file_get", map[string]any{"id": file["id"]})
	if b, _ := base64.StdEncoding.DecodeString(got["data"].(string)); string(b) != string(raw) || got["eof"] != true {
		t.Fatalf("%v", got)
	}
	dm := call(t, h, mine, "conv_create", map[string]any{"kind": "dm", "members": []string{writer}})["conversation"].(map[string]any)["cid"].(string)
	call(t, h, mine, "post", map[string]any{"cid": dm, "text": "what is in this?", "files": []string{file["id"].(string)}})
	eventually(t, "the turn", func() bool { return nodes.promptCount() == 1 })
	if p := nodes.lastPrompt(); !strings.Contains(p, "shot.png is saved in your folder as files/") {
		t.Fatalf("%s", p)
	}
	tok := tc.agentToken(fleetID, writer)
	do := func(op string, args []string, text string, files ...string) agentReply {
		return tc.asTurn(context.Background(), fleetID, agentRequest{MID: writer, Token: tok, Op: op, Args: args, Text: text, Files: files})
	}
	if r := do("post", []string{"dev"}, "hi dev"); r.Code == 0 {
		t.Fatal("posted without joining")
	}
	if r := do("join", []string{"hidden"}, ""); r.Code == 0 {
		t.Fatal("joined a private channel")
	}
	if r := do("join", []string{"#dev"}, ""); r.Code != 0 {
		t.Fatalf("%v", r)
	}
	if r := do("post", []string{"dev"}, "hi dev"); r.Code != 0 || !strings.Contains(r.Text, "Posted to #dev") {
		t.Fatalf("%v", r)
	}
	if r := do("dm", []string{"@coder"}, "can you check the build?"); r.Code != 0 {
		t.Fatalf("%v", r)
	}
	eventually(t, "coder's turn", func() bool { return nodes.promptCount() == 2 })
	if p := nodes.lastPrompt(); !strings.Contains(p, "DM with @writer") || !strings.Contains(p, "can you check the build?") {
		t.Fatalf("%s", p)
	}
	// An agent attaches a file it made.
	ftok := tc.asTurn(context.Background(), fleetID, agentRequest{MID: writer, Token: tok, Op: "file_put",
		Upload: filePutArgs{Name: "report.md", Data: base64.StdEncoding.EncodeToString([]byte("# Report")), Final: true}})
	var stored struct {
		File tcFile `json:"file"`
	}
	_ = json.Unmarshal(ftok.File.(json.RawMessage), &stored)
	fid := stored.File.ID
	if r := do("post", []string{"dev"}, "the report", fid); r.Code != 0 {
		t.Fatalf("%v", r)
	}
	last := lastFrom(msgs(t, h, mine, pub, ""), writer)
	if len(last["files"].([]any)) != 1 || last["runtime"] != "claude" {
		t.Fatalf("%v", last)
	}
	if r := do("reply", []string{last["id"].(string)}, "inline"); r.Code != 0 || strings.Contains(r.Text, "thread") {
		t.Fatalf("%v", r)
	}
	q := call(t, h, mine, "post", map[string]any{"cid": pub, "root": last["id"], "text": "a question in its thread"})["message"].(map[string]any)
	if r := do("reply", []string{q["id"].(string)}, "in thread"); r.Code != 0 {
		t.Fatalf("%v", r)
	}
	if r := do("read", []string{"dev"}, ""); r.Code != 0 || !strings.Contains(r.Text, "hi dev") || !strings.Contains(r.Text, "2 replies") {
		t.Fatalf("%v", r)
	}
	if r := do("read", []string{last["id"].(string)}, ""); !strings.Contains(r.Text, "in thread") {
		t.Fatalf("%v", r)
	}
	if r := do("members", nil, ""); !strings.Contains(r.Text, "@coder") || !strings.Contains(r.Text, "← you") {
		t.Fatalf("%v", r)
	}
	if r := do("channels", nil, ""); strings.Contains(r.Text, "hidden") || !strings.Contains(r.Text, "#dev (member)") {
		t.Fatalf("%v", r)
	}
	if r := do("edit", []string{last["id"].(string)}, "the final report"); r.Code != 0 {
		t.Fatalf("%v", r)
	}
	owner := call(t, h, mine, "post", map[string]any{"cid": pub, "text": "mine"})["message"].(map[string]any)
	if r := do("edit", []string{owner["id"].(string)}, "theirs"); r.Code == 0 {
		t.Fatal("an agent edited the owner's message")
	}
}

// Only the team-chat credential reaches its bucket, stream and files; it
// answers a node's request on the App namespace, and the browser hears its
// changes.
func TestOnlyTheTeamChatCredentialReachesItsStores(t *testing.T) {
	root := t.TempDir()
	authority, err := auth.Bootstrap(filepath.Join(root, "authority"))
	if err != nil {
		t.Fatal(err)
	}
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	address := l.Addr().String()
	l.Close()
	config := filepath.Join(root, "nats.conf")
	if err := os.WriteFile(config, []byte(authority.ServerConfig(address, filepath.Join(root, "js"))), 0o600); err != nil {
		t.Fatal(err)
	}
	opts, err := server.ProcessConfigFile(config)
	if err != nil {
		t.Fatal(err)
	}
	opts.NoLog, opts.NoSigs = true, true
	s, err := server.NewServer(opts)
	if err != nil {
		t.Fatal(err)
	}
	go s.Start()
	if !s.ReadyForConnections(10 * time.Second) {
		t.Fatal("broker did not start")
	}
	t.Cleanup(s.Shutdown)
	creds, err := authority.MintTeamChat(time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	nc := dial(t, "nats://"+address, nats.UserCredentialBytes(creds), nats.CustomInboxPrefix(auth.TeamChatInbox))
	nodes := newFakeAgents()
	tc := &TeamChat{Connect: func() (*nats.Conn, error) { return nc, nil }, Nodes: nodes, Key: []byte("0123456789abcdef0123456789abcdef"),
		Dir: t.TempDir(), Backups: filepath.Join(root, "backups"), poll: 20 * time.Millisecond}
	h, mine, _ := teamHost(t, tc)
	owner, err := authority.MintFleetApps(fleetID, time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	browser := dial(t, "nats://"+address, nats.UserJWTAndSeed(owner.JWT, owner.Seed), nats.CustomInboxPrefix(owner.InboxPrefix))
	heard := make(chan *nats.Msg, 64)
	if _, err := browser.ChanSubscribe("fleet."+fleetID+".apps.team-chat.events", heard); err != nil {
		t.Fatal(err)
	}
	_ = browser.Flush()
	writer := makeAgent(t, h, mine, "Writer", "n_mac", "claude", nil)
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "hello @writer"})
	select {
	case <-heard:
	case <-time.After(settle):
		t.Fatal("the owner's browser did not hear the change")
	}
	eventually(t, "the reply", func() bool { return lastFrom(msgs(t, h, mine, "general", ""), writer) != nil })
	// Files through the object store.
	up := call(t, h, mine, "file_put", map[string]any{"name": "a.txt", "data": base64.StdEncoding.EncodeToString([]byte("abc")), "final": true})
	got := call(t, h, mine, "file_get", map[string]any{"id": up["file"].(map[string]any)["id"]})
	if got["data"] != base64.StdEncoding.EncodeToString([]byte("abc")) {
		t.Fatalf("%v", got)
	}
	// A node (the App credential) asks for the agent, in its running turn.
	nodes.mu.Lock()
	nodes.hold = true
	nodes.mu.Unlock()
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "@writer hold on"})
	var turnID, cred string
	eventually(t, "a running turn", func() bool {
		fl, _ := tc.lockFleet(context.Background(), fleetID)
		defer fl.mu.Unlock()
		if tr := fl.turns[writer]; tr != nil && tr.State == "running" {
			turnID, cred = tr.ID, tr.Cred
			return true
		}
		return false
	})
	req, _ := json.Marshal(map[string]any{"mid": writer, "token": tc.agentToken(fleetID, writer), "op": "members", "turn": turnID, "cred": cred})
	msg, err := browser.Request("fleet."+fleetID+".apps.team-chat.rpc", req, 10*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	var reply agentReply
	_ = json.Unmarshal(msg.Data, &reply)
	if reply.Code != 0 || !strings.Contains(reply.Text, "@writer") {
		t.Fatalf("%v", reply)
	}
	// A snapshot of the bucket and the stream.
	path, keys, n, err := tc.Snapshot(context.Background(), time.Now())
	if err != nil || keys < 4 || n < 2 {
		t.Fatalf("%s %d %d %v", path, keys, n, err)
	}
	for name, mint := range map[string]func() ([]byte, error){
		"fleet user":    func() ([]byte, error) { return authority.MintFleetUser(fleetID) },
		"node":          func() ([]byte, error) { return authority.MintFleetNode(fleetID, "n_1") },
		"desktop":       func() ([]byte, error) { return authority.MintDesktopState(time.Hour) },
		"App (owner's)": func() ([]byte, error) { return nil, nil },
	} {
		raw, err := mint()
		if err != nil {
			t.Fatal(err)
		}
		var other *nats.Conn
		if raw == nil {
			other = browser
		} else {
			other = dial(t, "nats://"+address, nats.UserCredentialBytes(raw), nats.CustomInboxPrefix("_INBOX_"+fleetID))
		}
		js, _ := jetstream.New(other)
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		if _, err := js.KeyValue(ctx, TeamChatBucket); err == nil {
			t.Fatalf("a %s credential opened the bucket", name)
		}
		if _, err := js.Stream(ctx, TeamChatStream); err == nil {
			t.Fatalf("a %s credential opened the stream", name)
		}
		if _, err := js.ObjectStore(ctx, TeamChatFiles); err == nil {
			t.Fatalf("a %s credential opened the files", name)
		}
		cancel()
	}
}

func TestSnapshotRestoresTeamChatIntoEmptyStores(t *testing.T) {
	url := jetStream(t)
	tc := teamOn(t, url, newFakeAgents())
	h, mine, _ := teamHost(t, tc)
	call(t, h, mine, "conv_create", map[string]any{"kind": "channel", "name": "docs"})
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "keep me"})
	path, _, _, err := tc.Snapshot(context.Background(), time.Now())
	if err != nil {
		t.Fatal(err)
	}
	empty := teamOn(t, jetStream(t), newFakeAgents())
	keys, n, err := empty.Restore(context.Background(), path)
	if err != nil || keys < 4 || n != 1 {
		t.Fatalf("%d %d %v", keys, n, err)
	}
	h2, mine2, _ := teamHost(t, empty)
	if msgs(t, h2, mine2, "general", "")[0]["text"] != "keep me" || len(call(t, h2, mine2, "space_get", map[string]any{})["conversations"].([]any)) != 2 {
		t.Fatal("restore")
	}
}

func TestAgentRunGuardStopsLoopsUntilAPersonWrites(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	tc := teamOn(t, url, nodes)
	h, mine, _ := teamHost(t, tc)
	call(t, h, mine, "space_update", map[string]any{"settings": map[string]any{"hop_limit": 50, "agent_messages_in_a_row": 5}})
	nodes.reply = func(p string) (string, string) {
		if strings.Contains(p, "You are @ping") {
			return "@pong over", ""
		}
		return "@ping over", ""
	}
	makeAgent(t, h, mine, "Ping", "n_mac", "claude", nil)
	makeAgent(t, h, mine, "Pong", "n_ws", "codex", nil)
	count := func() (agents, lines int) {
		for _, m := range msgs(t, h, mine, "general", "") {
			switch {
			case m["from"] == "system" && strings.HasPrefix(m["text"].(string), "Agents paused here after 5 messages in a row"):
				lines++
			case m["from"] != tcOwner && m["from"] != "system":
				agents++
			}
		}
		return
	}
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "@ping start"})
	eventually(t, "the pause line", func() bool { _, l := count(); return l == 1 })
	time.Sleep(200 * time.Millisecond)
	if a, l := count(); a != 5 || l != 1 {
		t.Fatalf("%d agent messages, %d pause lines", a, l)
	}
	// A person's message lets them go on (and the guard counts again).
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "@ping once more"})
	eventually(t, "the second pause line", func() bool { _, l := count(); return l == 2 })
	if a, _ := count(); a != 10 {
		t.Fatalf("%d agent messages", a)
	}
}

func TestInboxRaisesTheHopAndTurnsPostAtMostTheirLimit(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	nodes.hold = true
	tc := teamOn(t, url, nodes)
	h, mine, _ := teamHost(t, tc)
	call(t, h, mine, "space_update", map[string]any{"settings": map[string]any{"posts_per_turn": 2}})
	writer := makeAgent(t, h, mine, "Writer", "n_mac", "claude", nil)
	coder := makeAgent(t, h, mine, "Coder", "n_ws", "codex", nil)
	dm := call(t, h, mine, "conv_create", map[string]any{"kind": "dm", "members": []string{writer}})["conversation"].(map[string]any)["cid"].(string)
	call(t, h, mine, "post", map[string]any{"cid": dm, "text": "hello"})
	eventually(t, "the turn", func() bool { return nodes.promptCount() == 1 })
	as := func(mid, op string, args []string, text string) agentReply {
		return tc.asTurn(context.Background(), fleetID, agentRequest{MID: mid, Token: tc.agentToken(fleetID, mid), Op: op, Args: args, Text: text})
	}
	// Coder (no turn) posts at hop 1; Writer takes it via inbox: its next post is hop 2.
	if r := as(coder, "dm", []string{"@writer"}, "@writer ping"); r.Code != 0 {
		t.Fatalf("%v", r)
	}
	if r := as(writer, "inbox", nil, ""); !strings.Contains(r.Text, "ping") {
		t.Fatalf("%v", r)
	}
	for _, text := range []string{"pong", "pong again"} {
		if r := as(writer, "dm", []string{"@coder"}, text); r.Code != 0 {
			t.Fatalf("%v", r)
		}
	}
	var cdm string
	for _, c := range call(t, h, mine, "space_get", map[string]any{})["conversations"].([]any) {
		cm := c.(map[string]any)
		if cm["kind"] == "dm" && cm["cid"] != dm {
			cdm = cm["cid"].(string)
		}
	}
	if cdm == "" {
		// The owner may not see agents' DMs; read through the agent instead.
		r := as(writer, "read", []string{"@coder"}, "")
		if !strings.Contains(r.Text, "pong") {
			t.Fatalf("%v", r)
		}
	}
	var hop int
	tc.mu.Lock()
	fls := tc.fleets
	tc.mu.Unlock()
	for _, fl := range fls {
		fl.mu.Lock()
		if tr := fl.turns[writer]; tr != nil {
			hop = tr.Hop
		}
		fl.mu.Unlock()
	}
	if hop != 1 {
		t.Fatalf("turn hop %d, want 1 (posts carry 2)", hop)
	}
	// Two posts used; the third is refused and the turn is stopped.
	if r := as(writer, "dm", []string{"@coder"}, "third"); r.Code == 0 || !strings.Contains(r.Text, "at most 2 messages") {
		t.Fatalf("%v", r)
	}
	eventually(t, "the posts line", func() bool {
		l := lastFrom(msgs(t, h, mine, dm, ""), "system")
		return l != nil && strings.Contains(l["text"].(string), "stopped after 2 messages")
	})
}

func TestSkipDeleteAndReplyPlacement(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	nodes.hold = true
	tc := teamOn(t, url, nodes)
	h, mine, _ := teamHost(t, tc)
	writer := makeAgent(t, h, mine, "Writer", "n_mac", "claude", nil)
	dm := call(t, h, mine, "conv_create", map[string]any{"kind": "dm", "members": []string{writer}})["conversation"].(map[string]any)["cid"].(string)
	first := call(t, h, mine, "post", map[string]any{"cid": dm, "text": "nothing really"})["message"].(map[string]any)["id"].(string)
	eventually(t, "the turn", func() bool { return nodes.promptCount() == 1 })
	as := func(op string, args []string, text string) agentReply {
		return tc.asTurn(context.Background(), fleetID, agentRequest{MID: writer, Token: tc.agentToken(fleetID, writer), Op: op, Args: args, Text: text})
	}
	if r := as("skip", []string{"nothing", "asked"}, ""); r.Code != 0 {
		t.Fatalf("%v", r)
	}
	nodes.release <- struct{}{}
	eventually(t, "the turn's end", func() bool {
		s := call(t, h, mine, "space_get", map[string]any{})["agent_status"].(map[string]any)[writer].(map[string]any)
		return s["state"] == "ready"
	})
	if l := msgs(t, h, mine, dm, ""); len(l) != 1 {
		t.Fatalf("posted after skip: %v", l)
	}
	// A delete wakes no one.
	call(t, h, mine, "delete", map[string]any{"id": first, "cid": dm})
	time.Sleep(150 * time.Millisecond)
	if nodes.promptCount() != 1 {
		t.Fatal("a delete woke the agent")
	}
	// A reply to a top-level channel message is inline; in a thread it stays there.
	top := call(t, h, mine, "post", map[string]any{"cid": "general", "text": "@writer hi"})["message"].(map[string]any)["id"].(string)
	eventually(t, "the second turn", func() bool { return nodes.promptCount() == 2 })
	if p := nodes.lastPrompt(); !strings.Contains(p, "post '#general'") || strings.Contains(p, "reply "+top) {
		t.Fatalf("%s", p)
	}
	if r := as("reply", []string{top}, "inline"); r.Code != 0 || strings.Contains(r.Text, "thread") {
		t.Fatalf("%v", r)
	}
	inThread := call(t, h, mine, "post", map[string]any{"cid": "general", "root": top, "text": "in thread"})["message"].(map[string]any)["id"].(string)
	if r := as("reply", []string{inThread}, "threaded"); r.Code != 0 || !strings.Contains(r.Text, "thread of "+top) {
		t.Fatalf("%v", r)
	}
	if r := as("reply", []string{first}, "dm inline"); r.Code != 0 || strings.Contains(r.Text, "thread") {
		t.Fatalf("%v", r)
	}
	// Replying to a thread's first message answers in the thread.
	if r := as("reply", []string{top}, "to the root"); r.Code != 0 || !strings.Contains(r.Text, "thread of "+top) {
		t.Fatalf("%v", r)
	}
	// A turn woken in a thread (Writer follows it) is told to reply to the
	// message itself, and who wrote it.
	nodes.release <- struct{}{}
	eventually(t, "the thread turn", func() bool { return nodes.promptCount() == 3 })
	p := nodes.lastPrompt()
	if !strings.Contains(p, "reply "+inThread) || !strings.Contains(p, "(person, space owner)") || !strings.Contains(p, "People in this space: @owner (person, space owner)") {
		t.Fatalf("%s", p)
	}
	if r := as("members", nil, ""); !strings.Contains(r.Text, "@owner  Owner  (person, space owner)") || !strings.Contains(r.Text, "(agent: Claude Code") {
		t.Fatalf("%v", r)
	}
}

func TestPeopleAndAgentsAreNamedAndOldHandlesStillMention(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	tc := teamOn(t, url, nodes)
	h, mine, _ := teamHost(t, tc)
	writer := makeAgent(t, h, mine, "Writer", "n_mac", "claude", nil)
	coder := makeAgent(t, h, mine, "Coder", "n_mac", "codex", nil)
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "@coder hello"})
	eventually(t, "coder's turn", func() bool { return nodes.promptCount() == 1 })
	call(t, h, mine, "me_update", map[string]any{"name": "Weize", "handle": "weize"})
	// An @owner written before the change still names the person.
	m := call(t, h, mine, "post", map[string]any{"cid": "general", "text": "@writer ask @coder something; @owner is me"})["message"].(map[string]any)
	if ms, _ := m["mentions"].([]any); len(ms) != 3 {
		t.Fatalf("mentions %v", m["mentions"])
	}
	var p string
	eventually(t, "writer's turn", func() bool {
		nodes.mu.Lock()
		defer nodes.mu.Unlock()
		for _, x := range nodes.prompts {
			if strings.Contains(x, "You are @writer") {
				p = x
			}
		}
		return p != "" && writer != ""
	})
	for _, want := range []string{"@weize (person, space owner) at", "ask @coder something; @weize is me", "People in this space: @weize (person, space owner)"} {
		if !strings.Contains(p, want) {
			t.Fatalf("%q not in %s", want, p)
		}
	}
	space := call(t, h, mine, "space_get", map[string]any{})
	var me map[string]any
	for _, x := range space["members"].([]any) {
		if x.(map[string]any)["mid"] == tcOwner {
			me = x.(map[string]any)
		}
	}
	if fmt.Sprint(me["prev_handles"]) != "[owner]" {
		t.Fatalf("%v", me)
	}
	// The brief lists people and agents.
	nodes.mu.Lock()
	brief := str(nodes.setups[len(nodes.setups)-1]["agent_md"])
	nodes.mu.Unlock()
	if !strings.Contains(brief, "People:\n- @weize (Weize, the space owner)") || !strings.Contains(brief, "- @coder (Coder, Codex: ") ||
		!strings.Contains(brief, "Each turn works for one person") {
		t.Fatalf("%s", brief)
	}
	// A deleted agent keeps its name for its messages.
	eventually(t, "deleted between turns", func() bool {
		_, out := rpc(t, h, mine, "agent_control", map[string]any{"mid": coder, "action": "delete"})
		return out["success"] == true
	})
	space = call(t, h, mine, "space_get", map[string]any{})
	f := space["space"].(map[string]any)["formers"].(map[string]any)[coder].(map[string]any)
	if f["name"] != "Coder" || f["handle"] != "coder" || f["runtime"] != "codex" {
		t.Fatalf("%v", f)
	}
}

func TestLiveLinesArePlainWords(t *testing.T) {
	for in, want := range map[string]string{
		"cat /Users/x/PantheonAgents/writer/AGENT.md; echo ---": "Reading AGENT.md",
		"cd /tmp && go test ./...":                              "Running tests",
		"sleep 25; '/a/.team/pantheon-team' inbox":              "Checking new messages",
		"python3 /tmp/run.py --x":                               "Running run.py",
		"echo $((1+2)) | tr -d x":                               "Running: echo $((1+2)) | tr -d x",
		"sleep 90":                                              "Waiting: sleep 90",
		"API_TOKEN=abc123 ./deploy --key sk-livesecret":         "Running: API_TOKEN=… ./deploy --key …",
	} {
		if got := toolLine(codingagents.Event{Kind: codingagents.KindShell, Input: in}); got != want {
			t.Errorf("%q: %q, want %q", in, got, want)
		}
	}
}

func TestTurnHopIsTheFurthestSinceAPersonWrote(t *testing.T) {
	fl := &tcFleet{members: map[string]*tcMember{"owner": {MID: "owner", Kind: "person"}, "a1": {MID: "a1", Kind: "agent"}}}
	ev := func(id, from string, hop int) tcWake { return tcWake{ID: id, Kind: "post", From: from, Hop: hop} }
	for _, c := range []struct {
		events []tcWake
		want   int
	}{
		{[]tcWake{ev("01B", "a1", 3), ev("01A", "a1", 1)}, 3},                        // a stale low hop does not pull it back
		{[]tcWake{ev("01A", "owner", 0), ev("01B", "a1", 1)}, 1},                     // after the person's message
		{[]tcWake{ev("01A", "a1", 5), ev("01B", "owner", 0)}, 0},                     // the person wrote last
		{[]tcWake{ev("01A", "a1", 5), ev("01B", "owner", 0), ev("01C", "a1", 2)}, 2}, // a new chain
	} {
		if got := turnHop(fl, c.events); got != c.want {
			t.Errorf("%v: %d, want %d", c.events, got, c.want)
		}
	}
}

// An exchange Team Chat stopped stays stopped: an unrelated DM or a person's
// FYI there does not let agents wake each other again; a person asking to
// continue does. Commands with no channel or no text fail loudly.
func TestAStoppedExchangeStaysStopped(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	nodes.hold = true
	tc := teamOn(t, url, nodes)
	h, mine, _ := teamHost(t, tc)
	call(t, h, mine, "space_update", map[string]any{"settings": map[string]any{"hop_limit": 2}})
	writer := makeAgent(t, h, mine, "Writer", "n_mac", "claude", nil)
	makeAgent(t, h, mine, "Coder", "n_ws", "codex", nil)
	ctx := context.Background()
	as := func(mid, op string, args []string, text string, files ...string) agentReply {
		return tc.asTurn(ctx, fleetID, agentRequest{MID: mid, Token: tc.agentToken(fleetID, mid), Op: op, Args: args, Text: text, Files: files})
	}
	// Loud failures: no channel (an unquoted #general is a shell comment), no text.
	if r := as(writer, "post", nil, ""); r.Code == 0 || !strings.Contains(r.Text, "Quote the channel") {
		t.Fatalf("%v", r)
	}
	if r := as(writer, "post", []string{"general"}, "  \n"); r.Code == 0 || !strings.Contains(r.Text, "no text") {
		t.Fatalf("%v", r)
	}
	if r := as(writer, "post", []string{"general"}, "", "f_missing"); r.Code == 0 || !strings.Contains(r.Text, "no text") {
		t.Fatalf("a file-only post: %v", r)
	}
	if r := as(writer, "post", []string{"general"}, "hello, plain name"); r.Code != 0 {
		t.Fatalf("channel without #: %v", r)
	}

	// The person asks for a relay; agents answer each other until the hop line.
	nodes.reply = func(p string) (string, string) {
		if strings.Contains(p, "You are @writer") {
			return "@coder next", ""
		}
		return "@writer next", ""
	}
	nodes.hold = false
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "@writer count with the coder, keep going until Team Chat stops you"})
	eventually(t, "the hop line", func() bool {
		l := lastFrom(msgs(t, h, mine, "general", ""), "system")
		return l != nil && strings.Contains(l["text"].(string), "They stay stopped until a person asks them to continue")
	})
	nodes.mu.Lock()
	nodes.hold = true
	nodes.mu.Unlock()
	refused := func(why string) {
		t.Helper()
		if r := as(writer, "post", []string{"#general"}, "@coder 3"); r.Code == 0 || !strings.Contains(r.Text, "stays stopped") {
			t.Fatalf("%s: %v", why, r)
		}
	}
	refused("after the stop")
	// An unrelated DM does not reopen it.
	dm := call(t, h, mine, "conv_create", map[string]any{"kind": "dm", "members": []string{writer}})["conversation"].(map[string]any)["cid"].(string)
	before := nodes.promptCount()
	call(t, h, mine, "post", map[string]any{"cid": dm, "text": "unrelated: what is 3+4?"})
	eventually(t, "the DM turn", func() bool { return nodes.promptCount() > before })
	refused("after an unrelated DM")
	// Nor does a person's FYI in the channel.
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "FYI only: stepping out. Don't continue anything."})
	refused("after an FYI")
	// The turn input marks it closed.
	if p := nodes.lastPrompt(); !strings.Contains(p, "Closed exchanges") || !strings.Contains(p, "#general: stopped at") {
		t.Fatalf("%s", p)
	}
	// Writing to people there is fine.
	if r := as(writer, "post", []string{"#general"}, "@weize 3+4 = 7"); r.Code != 0 {
		t.Fatalf("%v", r)
	}
	// A person asking to continue reopens it.
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "ok, please continue the count"})
	if r := as(writer, "post", []string{"#general"}, "@coder 3"); r.Code != 0 {
		t.Fatalf("after continue: %v", r)
	}
	if !asksToContinue("@writer keep going") || asksToContinue("nothing needed, don't continue") || asksToContinue("FYI only, nothing is needed") {
		t.Fatal("asksToContinue")
	}
}

// What an agent posts before its runtime names the model gets the model when
// the turn ends.
func TestPostsGetTheTurnsModelAtTheEnd(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	nodes.hold = true
	tc := teamOn(t, url, nodes)
	h, mine, _ := teamHost(t, tc)
	writer := makeAgent(t, h, mine, "Writer", "n_mac", "claude", nil)
	dm := call(t, h, mine, "conv_create", map[string]any{"kind": "dm", "members": []string{writer}})["conversation"].(map[string]any)["cid"].(string)
	first := call(t, h, mine, "post", map[string]any{"cid": dm, "text": "hi"})["message"].(map[string]any)["id"].(string)
	eventually(t, "the turn", func() bool { return nodes.promptCount() == 1 })
	r := tc.asTurn(context.Background(), fleetID, agentRequest{MID: writer, Token: tc.agentToken(fleetID, writer), Op: "reply", Args: []string{first}, Text: "hello"})
	if r.Code != 0 {
		t.Fatalf("%v", r)
	}
	tc.mu.Lock()
	fl := tc.fleets[fleetID]
	tc.mu.Unlock()
	fl.mu.Lock()
	fl.turns[writer].Model = "openrouter/deepseek/deepseek-v4.1-flash"
	fl.mu.Unlock()
	tc.finish(context.Background(), fl, writer, codingagents.Event{Type: "done", Model: "openrouter/deepseek/deepseek-v4.1-flash"})
	l := msgs(t, h, mine, dm, "")
	if last := l[len(l)-1]; last["text"] != "hello" || last["model"] != "openrouter/deepseek/deepseek-v4.1-flash" {
		t.Fatalf("%v", last)
	}
}

func waitFor(ok func() bool) bool {
	deadline := time.Now().Add(settle)
	for !ok() {
		if time.Now().After(deadline) {
			return false
		}
		time.Sleep(10 * time.Millisecond)
	}
	return true
}

// A Pantheon Agent whose Agent App is still starting (a new account's first
// minutes) shows Starting; its messages wait, no failure line is written,
// and they are answered once the App is ready. A turn that still fails
// because the App was not ready waits again; only a long wait asks the owner.
func TestMessagesWaitForTheAgentAppToBeReady(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	nodes.detect = append(nodes.detect, map[string]any{"id": "pantheon", "conversation": true, "signed_in": true})
	tc := teamOn(t, url, nodes)
	var appMu sync.Mutex
	app := "starting"
	tc.AgentApp = func(string) (string, bool) {
		appMu.Lock()
		defer appMu.Unlock()
		return app, true
	}
	setApp := func(s string) {
		appMu.Lock()
		app = s
		appMu.Unlock()
	}
	tc.appRecheck, tc.appWait = 20*time.Millisecond, 600*time.Millisecond
	h, mine, _ := teamHost(t, tc)
	pan := makeAgent(t, h, mine, "Assistant", "n_ws", "pantheon", nil)
	statusOf := func() map[string]any {
		return call(t, h, mine, "space_get", map[string]any{})["agent_status"].(map[string]any)[pan].(map[string]any)
	}
	if s := statusOf(); s["state"] != "starting" || !strings.Contains(s["reason"].(string), "getting the Pantheon Agent ready") {
		t.Fatalf("before any message: %v", s)
	}
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "Hello @assistant!"})
	time.Sleep(150 * time.Millisecond)
	if n := nodes.promptCount(); n != 0 {
		t.Fatalf("a turn started while the App was starting (%d)", n)
	}
	if s := statusOf(); s["state"] != "starting" || s["queue"] != float64(1) || s["cid"] != "general" {
		t.Fatalf("waiting: %v", s)
	}
	if line := lastFrom(msgs(t, h, mine, "general", ""), "system"); line != nil {
		t.Fatalf("a failure line while starting: %v", line)
	}
	setApp("ready")
	eventually(t, "the answer once ready", func() bool { return lastFrom(msgs(t, h, mine, "general", ""), pan) != nil })

	// The App said ready, but the turn found it starting (it restarted): wait again.
	failOnce := true
	nodes.mu.Lock()
	nodes.reply = func(string) (string, string) {
		if failOnce {
			failOnce = false
			return "", `Could not start Pantheon Agent: App "agent" is not ready (starting); check it in Fleet`
		}
		return "Hi again.", ""
	}
	nodes.mu.Unlock()
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "Again @assistant?"})
	eventually(t, "the second answer", func() bool {
		m := lastFrom(msgs(t, h, mine, "general", ""), pan)
		return m != nil && m["text"] == "Hi again."
	})
	if line := lastFrom(msgs(t, h, mine, "general", ""), "system"); line != nil {
		t.Fatalf("a failure line for a starting App: %v", line)
	}

	// Starting for longer than the wait: the owner is asked, in plain words.
	setApp("starting")
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "Third @assistant?"})
	eventually(t, "the long-wait line", func() bool { return lastFrom(msgs(t, h, mine, "general", ""), "system") != nil })
	line := lastFrom(msgs(t, h, mine, "general", ""), "system")
	if text := line["text"].(string); !strings.Contains(text, "has not got the Pantheon Agent ready") ||
		strings.Contains(text, "Coding Agents") || line["action"] != "retry" {
		t.Fatalf("%v", line)
	}
	if s := statusOf(); s["state"] != "attention" || s["queue"] != float64(1) {
		t.Fatalf("after the long wait: %v", s)
	}
}

// A person's message that names no one, right after an agent answered them in
// a channel, wakes that agent (it decides whether it is for it); naming
// someone, a later moment, or an agent's own message does not.
func TestAFollowUpWakesTheAgentThatJustAnswered(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	nodes.hold = true
	tc := teamOn(t, url, nodes)
	now := time.Now()
	tc.now = func() time.Time { return now }
	h, mine, _ := teamHost(t, tc)
	writer := makeAgent(t, h, mine, "Writer", "n_mac", "claude", nil)
	coder := makeAgent(t, h, mine, "Coder", "n_ws", "codex", nil)
	ch := call(t, h, mine, "conv_create", map[string]any{"kind": "channel", "name": "docs", "members": []string{writer, coder}})["conversation"].(map[string]any)["cid"].(string)
	queue := func(mid string) any {
		return call(t, h, mine, "space_get", map[string]any{})["agent_status"].(map[string]any)[mid].(map[string]any)["queue"]
	}

	call(t, h, mine, "post", map[string]any{"cid": ch, "text": "@writer where is the draft?"})
	eventually(t, "writer's turn", func() bool { return nodes.promptCount() == 1 })
	token := tc.agentToken(fleetID, writer)
	if r := tc.asTurn(context.Background(), fleetID, agentRequest{MID: writer, Token: token, Op: "post", Args: []string{"docs"}, Text: "In docs/draft.md."}); r.Code != 0 {
		t.Fatalf("%v", r)
	}
	// The next question names no one: it follows up on Writer's answer.
	call(t, h, mine, "post", map[string]any{"cid": ch, "text": "and which section is new?"})
	time.Sleep(50 * time.Millisecond)
	if q := queue(writer); q != float64(1) {
		t.Fatalf("writer's queue after a follow-up: %v", q)
	}
	if q := queue(coder); q != float64(0) {
		t.Fatalf("a follow-up woke another agent: %v", q)
	}
	// Naming someone else is not a follow-up, and neither is the next
	// unaddressed line after it.
	call(t, h, mine, "post", map[string]any{"cid": ch, "text": "@coder can you check it?"})
	call(t, h, mine, "post", map[string]any{"cid": ch, "text": "no rush"})
	time.Sleep(50 * time.Millisecond)
	if q := queue(writer); q != float64(1) {
		t.Fatalf("writer was woken after the person turned to coder: %v", q)
	}
	// Long after an answer, an unaddressed line wakes no one.
	if r := tc.asTurn(context.Background(), fleetID, agentRequest{MID: writer, Token: token, Op: "post", Args: []string{"docs"}, Text: "Section 3."}); r.Code != 0 {
		t.Fatalf("%v", r)
	}
	now = now.Add(tcFollowUpWindow + time.Minute)
	call(t, h, mine, "post", map[string]any{"cid": ch, "text": "thinking out loud"})
	time.Sleep(50 * time.Millisecond)
	if q := queue(writer); q != float64(1) {
		t.Fatalf("an old exchange woke writer: %v", q)
	}
}

// In a back-and-forth with one person, a follow-up is only that person's next
// line soon after the agent's answer: a line minutes later, one that opens by
// naming someone else, or one after a pause in the exchange waits for the
// check-in (where the agent decides), so the agent does not answer every
// message in the channel.
func TestAFollowUpIsOnlyTheNextLineOfTheExchange(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	nodes.hold = true
	tc := teamOn(t, url, nodes)
	now := time.Now()
	tc.now = func() time.Time { return now }
	h, mine, _ := teamHost(t, tc)
	writer := makeAgent(t, h, mine, "Writer", "n_mac", "claude", nil)
	coder := makeAgent(t, h, mine, "Coder", "n_ws", "codex", nil)
	ch := call(t, h, mine, "conv_create", map[string]any{"kind": "channel", "name": "docs", "members": []string{writer, coder}, "agent_reply": "checkin"})["conversation"].(map[string]any)["cid"].(string)
	queue := func(mid string) float64 {
		return call(t, h, mine, "space_get", map[string]any{})["agent_status"].(map[string]any)[mid].(map[string]any)["queue"].(float64)
	}
	// The agents a line wakes (Writer's turn stays running: its wakes queue; Coder would start one).
	woke := func(text string) []string {
		t.Helper()
		before, prompts := queue(writer), nodes.promptCount()
		call(t, h, mine, "post", map[string]any{"cid": ch, "text": text})
		var w []string
		if queue(writer) > before {
			w = append(w, writer)
		}
		if nodes.promptCount() > prompts || queue(coder) > 0 {
			w = append(w, coder)
		}
		return w
	}
	call(t, h, mine, "post", map[string]any{"cid": ch, "text": "@writer where is the draft?"})
	eventually(t, "writer's turn", func() bool { return nodes.promptCount() == 1 })
	token := tc.agentToken(fleetID, writer)
	answer := func(text string) {
		t.Helper()
		if r := tc.asTurn(context.Background(), fleetID, agentRequest{MID: writer, Token: token, Op: "post", Args: []string{"docs"}, Text: text}); r.Code != 0 {
			t.Fatalf("%v", r)
		}
	}
	answer("In docs/draft.md.")

	// Right after the answer, the person's next line continues the exchange.
	now = now.Add(30 * time.Second)
	if w := woke("and which section is new?"); len(w) != 1 || w[0] != writer {
		t.Fatalf("the next line right after the answer: woke %v", w)
	}
	// A line that opens by naming someone else (no @) is for them.
	answer("Section 3.")
	now = now.Add(20 * time.Second)
	if w := woke("Coder, can you check section 3?"); len(w) != 0 {
		t.Fatalf("a line addressed to Coder by name: woke %v", w)
	}
	// Minutes after the answer, an unaddressed line is a new topic: it waits for the check-in.
	answer("Section 4 is new too.")
	now = now.Add(tcFollowUpWindow + time.Minute)
	if w := woke("does anyone know when the review is?"); len(w) != 0 {
		t.Fatalf("a line %v after the answer: woke %v", tcFollowUpWindow+time.Minute, w)
	}
	// "ok" right after an answer still reaches the agent (it decides, and skips), but a line
	// long after the answer is not a follow-up because the person's own "ok" came in between.
	answer("Section 5 is the appendix.")
	now = now.Add(20 * time.Second)
	woke("ok")
	now = now.Add(12 * time.Minute)
	if w := woke("lunch at noon?"); len(w) != 0 {
		t.Fatalf("a line 12 minutes after the answer (the person's own line between): woke %v", w)
	}
	// Opening with the agent's own name is for it.
	answer("Noted.")
	now = now.Add(20 * time.Second)
	if w := woke("Writer, also add a summary"); len(w) != 1 || w[0] != writer {
		t.Fatalf("a line addressed to Writer by name: woke %v", w)
	}
}

// A follow-up the agent judges not for it posts nothing: its skip wins over its final text.
func TestASkippedFollowUpPostsNothing(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	nodes.hold = true
	tc := teamOn(t, url, nodes)
	h, mine, _ := teamHost(t, tc)
	writer := makeAgent(t, h, mine, "Writer", "n_mac", "claude", nil)
	ch := call(t, h, mine, "conv_create", map[string]any{"kind": "channel", "name": "docs", "members": []string{writer}, "agent_reply": "checkin"})["conversation"].(map[string]any)["cid"].(string)
	as := func(op string, args []string, text string) {
		t.Helper()
		if r := tc.asTurn(context.Background(), fleetID, agentRequest{MID: writer, Token: tc.agentToken(fleetID, writer), Op: op, Args: args, Text: text}); r.Code != 0 {
			t.Fatalf("%v", r)
		}
	}
	idle := func() bool {
		s := call(t, h, mine, "space_get", map[string]any{})["agent_status"].(map[string]any)[writer].(map[string]any)
		return s["state"] == "ready" && s["queue"] == float64(0)
	}
	call(t, h, mine, "post", map[string]any{"cid": ch, "text": "@writer where is the draft?"})
	eventually(t, "writer's turn", func() bool { return nodes.promptCount() == 1 })
	as("post", []string{"docs"}, "In docs/draft.md.")
	nodes.release <- struct{}{}
	eventually(t, "writer idle", idle)
	call(t, h, mine, "post", map[string]any{"cid": ch, "text": "anyone up for lunch?"})
	eventually(t, "the follow-up turn", func() bool { return nodes.promptCount() == 2 })
	if p := nodes.lastPrompt(); !strings.Contains(p, "skip") {
		t.Fatalf("the follow-up prompt does not offer skip: %s", p)
	}
	as("skip", []string{"it", "is", "for", "the", "room"}, "")
	nodes.release <- struct{}{} // its final text is "Done."
	eventually(t, "writer idle", idle)
	if l := msgs(t, h, mine, ch, ""); len(l) != 3 {
		t.Fatalf("a skipped follow-up posted: %v", l)
	}
}

// A new space's #general and a new channel wake their agents on every message
// (each decides whether to answer, and is told so); a channel set to
// "mention" does not.
// By default a channel answers an @mention at once and its agents look in on the rest (checkin); one set to
// "all" wakes its agents on every message, each told to answer only what is for it.
func TestAnEveryMessageChannelWakesItsAgents(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	nodes.hold = true
	tc := teamOn(t, url, nodes)
	tc.channelReply = ""
	h, mine, _ := teamHost(t, tc)
	writer := makeAgent(t, h, mine, "Writer", "n_mac", "claude", nil)
	plain := call(t, h, mine, "conv_create", map[string]any{"kind": "channel", "name": "notes"})["conversation"].(map[string]any)
	if plain["agent_reply"] != "checkin" {
		t.Fatalf("a new channel: %v", plain["agent_reply"])
	}
	for _, c := range call(t, h, mine, "space_get", map[string]any{})["conversations"].([]any) {
		if c := c.(map[string]any); c["cid"] == "general" && c["agent_reply"] != "checkin" {
			t.Fatalf("#general: %v", c["agent_reply"])
		}
	}
	ch := call(t, h, mine, "conv_create", map[string]any{"kind": "channel", "name": "docs", "members": []string{writer}, "agent_reply": "all"})["conversation"].(map[string]any)
	call(t, h, mine, "post", map[string]any{"cid": ch["cid"], "text": "anyone around?"})
	eventually(t, "writer's turn", func() bool { return nodes.promptCount() == 1 })
	if p := nodes.lastPrompt(); !strings.Contains(p, "It does not name you") || !strings.Contains(p, "skip") {
		t.Fatalf("turn input: %s", p)
	}
}

// An @mention added by an edit asks that agent, as the message would have had it named it when posted;
// a later edit reaches it as an edit, not as a new ask.
func TestAnEditThatAddsAMentionWakesThatAgent(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	tc := teamOn(t, url, nodes) // channels answer when @mentioned
	h, mine, _ := teamHost(t, tc)
	writer := makeAgent(t, h, mine, "Writer", "n_mac", "claude", nil)
	m := call(t, h, mine, "post", map[string]any{"cid": "general", "text": "can someone check the figure legend?"})["message"].(map[string]any)
	time.Sleep(150 * time.Millisecond)
	if nodes.promptCount() != 0 {
		t.Fatal("a message naming no one woke an agent")
	}
	call(t, h, mine, "edit", map[string]any{"id": m["id"], "text": "@writer can someone check the figure legend?"})
	eventually(t, "the mention's turn", func() bool { return nodes.promptCount() == 1 })
	p := nodes.lastPrompt()
	if !strings.Contains(p, "["+m["id"].(string)+"] (edited)") || !strings.Contains(p, "@writer can someone check") {
		t.Fatalf("%s", p)
	}
	eventually(t, "the reply", func() bool { return lastFrom(msgs(t, h, mine, "general", ""), writer) != nil })
	call(t, h, mine, "edit", map[string]any{"id": m["id"], "text": "@writer can someone check the figure legend and axis labels?"})
	eventually(t, "the second edit's turn", func() bool { return nodes.promptCount() == 2 })
	if p := nodes.lastPrompt(); !strings.Contains(p, "edited message "+m["id"].(string)) {
		t.Fatalf("%s", p)
	}
}

// A "checkin" channel (the default): an @mention answers at once; every CheckinMinutes an idle agent looks
// in on people's messages there since it last looked, and with none nothing runs.
func TestAgentsLookInOnTheirChannelsEveryFewMinutes(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	nodes.reply = func(string) (string, string) { return "", "" } // it looks, and says nothing
	tc := teamOn(t, url, nodes)
	tc.channelReply = "checkin"
	clock := time.Now()
	var mu sync.Mutex
	tc.now = func() time.Time { mu.Lock(); defer mu.Unlock(); return clock }
	later := func(d time.Duration) { mu.Lock(); clock = clock.Add(d); mu.Unlock() }
	h, mine, _ := teamHost(t, tc)
	writer := makeAgent(t, h, mine, "Writer", "n_mac", "claude", nil)
	// An agent whose computer is away skips the look: it queues nothing and asks no one to start anything.
	nodes.mu.Lock()
	nodes.online["n_off"] = true
	nodes.mu.Unlock()
	away := makeAgent(t, h, mine, "Away", "n_off", "claude", nil)
	nodes.mu.Lock()
	nodes.online["n_off"] = false
	nodes.mu.Unlock()
	sp := call(t, h, mine, "space_get", map[string]any{})
	for _, c := range sp["conversations"].([]any) {
		if c := c.(map[string]any); c["cid"] == "general" && c["agent_reply"] != "checkin" {
			t.Fatalf("#general: %v", c["agent_reply"])
		}
	}
	ctx := context.Background()
	tc.sweep(ctx) // its clock starts
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "does anyone know the PCR cycle count we used?"})
	tc.sweep(ctx)
	time.Sleep(150 * time.Millisecond)
	if nodes.promptCount() != 0 {
		t.Fatal("an unaddressed message woke an agent at once")
	}
	later(6 * time.Minute)
	tc.sweep(ctx)
	eventually(t, "the check-in", func() bool { return nodes.promptCount() == 1 })
	if p := nodes.lastPrompt(); !strings.Contains(p, "PCR cycle count") || !strings.Contains(p, "you look in on") {
		t.Fatalf("%s", p)
	}
	eventually(t, "the turn's end", func() bool {
		s := call(t, h, mine, "space_get", map[string]any{})["agent_status"].(map[string]any)[writer].(map[string]any)
		return s["state"] == "ready" && s["queue"] == float64(0)
	})
	if s := call(t, h, mine, "space_get", map[string]any{})["agent_status"].(map[string]any)[away].(map[string]any); s["queue"] != float64(0) && s["queue"] != nil {
		t.Fatalf("an agent whose computer is away was asked to look: %v", s)
	}
	// Nothing new: no turn, however long.
	later(6 * time.Minute)
	tc.sweep(ctx)
	time.Sleep(150 * time.Millisecond)
	if nodes.promptCount() != 1 {
		t.Fatal("a check-in with nothing new ran a turn")
	}
	// An @mention still answers at once.
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "@writer and the annealing temperature?"})
	eventually(t, "the mention's turn", func() bool { return nodes.promptCount() == 2 })
}

// A space made when channels answered only when @mentioned moves them to "checkin" once; a channel set
// back to "mention" after that stays so.
// The space's "Minutes between check-ins" is what the check-in loop waits: set to 15, a look does not come
// at 6 minutes but at 15; out of its range the service says so.
func TestTheCheckinIntervalIsTheSpaceSetting(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	nodes.reply = func(string) (string, string) { return "", "" }
	tc := teamOn(t, url, nodes)
	tc.channelReply = "checkin"
	clock := time.Now()
	var mu sync.Mutex
	tc.now = func() time.Time { mu.Lock(); defer mu.Unlock(); return clock }
	later := func(d time.Duration) { mu.Lock(); clock = clock.Add(d); mu.Unlock() }
	h, mine, _ := teamHost(t, tc)
	makeAgent(t, h, mine, "Writer", "n_mac", "claude", nil)
	if e := refused(t, h, mine, "space_update", map[string]any{"settings": map[string]any{"checkin_minutes": 0}}); !strings.Contains(e, "Minutes between check-ins is between 1 and 120") {
		t.Fatalf("0 minutes between check-ins: %s", e)
	}
	r := call(t, h, mine, "space_update", map[string]any{"settings": map[string]any{"checkin_minutes": 15}})
	if got := r["space"].(map[string]any)["settings"].(map[string]any)["checkin_minutes"]; got != float64(15) {
		t.Fatalf("space_update: checkin_minutes %v", got)
	}
	if got := call(t, h, mine, "space_get", map[string]any{})["space"].(map[string]any)["settings"].(map[string]any)["checkin_minutes"]; got != float64(15) {
		t.Fatalf("space_get: checkin_minutes %v", got)
	}
	ctx := context.Background()
	tc.sweep(ctx)
	call(t, h, mine, "post", map[string]any{"cid": "general", "text": "does anyone know the PCR cycle count we used?"})
	later(6 * time.Minute)
	tc.sweep(ctx)
	time.Sleep(150 * time.Millisecond)
	if nodes.promptCount() != 0 {
		t.Fatal("a check-in came at 6 minutes with the interval set to 15")
	}
	later(10 * time.Minute)
	tc.sweep(ctx)
	eventually(t, "the check-in at 16 minutes", func() bool { return nodes.promptCount() == 1 })
}

func TestOlderSpacesMoveToCheckinsOnce(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	old := teamOn(t, url, nodes) // channels answer when @mentioned
	h, mine, _ := teamHost(t, old)
	lab := call(t, h, mine, "conv_create", map[string]any{"kind": "channel", "name": "lab"})["conversation"].(map[string]any)["cid"].(string)
	replyOf := func(h *Host, cid string) any {
		for _, c := range call(t, h, mine, "space_get", map[string]any{})["conversations"].([]any) {
			if c := c.(map[string]any); c["cid"] == cid {
				return c["agent_reply"]
			}
		}
		return nil
	}
	if replyOf(h, "general") != "mention" || replyOf(h, lab) != "mention" {
		t.Fatal("the older space's channels")
	}
	now := teamOn(t, url, nodes)
	now.channelReply = "checkin"
	h2, _, _ := teamHost(t, now)
	if replyOf(h2, "general") != "checkin" || replyOf(h2, lab) != "checkin" {
		t.Fatalf("not moved: %v %v", replyOf(h2, "general"), replyOf(h2, lab))
	}
	call(t, h2, mine, "conv_update", map[string]any{"cid": lab, "agent_reply": "mention"})
	again := teamOn(t, url, nodes)
	again.channelReply = "checkin"
	h3, _, _ := teamHost(t, again)
	if replyOf(h3, lab) != "mention" || replyOf(h3, "general") != "checkin" {
		t.Fatalf("moved twice: %v %v", replyOf(h3, lab), replyOf(h3, "general"))
	}
}

// A check-in that waited (its agent's computer was away) is dropped once it is no longer news.
func TestAStaleCheckinIsDropped(t *testing.T) {
	url := jetStream(t)
	nodes := newFakeAgents()
	tc := teamOn(t, url, nodes)
	tc.channelReply = "checkin"
	clock := time.Now()
	var mu sync.Mutex
	tc.now = func() time.Time { mu.Lock(); defer mu.Unlock(); return clock }
	h, mine, _ := teamHost(t, tc)
	nodes.mu.Lock()
	nodes.online["n_off"] = true
	nodes.mu.Unlock()
	away := makeAgent(t, h, mine, "Away", "n_off", "claude", nil)
	nodes.mu.Lock()
	nodes.online["n_off"] = false
	nodes.mu.Unlock()
	ctx := context.Background()
	var fid string
	tc.fleetsMu.Lock()
	for id := range tc.fleets {
		fid = id
	}
	tc.fleetsMu.Unlock()
	fl, err := tc.lockFleet(ctx, fid)
	if err != nil {
		t.Fatal(err)
	}
	tc.enqueue(ctx, fl, away, tcWake{ID: "m1", Event: "m1", CID: "general", Kind: "post", Reason: "checkin", From: tcOwner, At: tc.stamp()})
	fl.mu.Unlock()
	queue := func() any {
		return call(t, h, mine, "space_get", map[string]any{})["agent_status"].(map[string]any)[away].(map[string]any)["queue"]
	}
	if queue() != float64(1) {
		t.Fatalf("queue %v", queue())
	}
	mu.Lock()
	clock = clock.Add(tcCheckinWindow + time.Minute)
	mu.Unlock()
	tc.sweep(ctx)
	eventually(t, "the stale check-in dropped", func() bool { q := queue(); return q == nil || q == float64(0) })
}
