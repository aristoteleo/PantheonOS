package lifecycle

import (
	"context"
	"os"
	"path/filepath"
	"sort"
	"sync"
	"testing"
	"time"
)

// fakeProcesses replaces the process scan and signals: pids in alive run
// until signalled; ignoreTERM pids only end on SIGKILL.
type fakeProcesses struct {
	mu         sync.Mutex
	table      processTable
	alive      map[int]bool
	ignoreTERM map[int]bool
	signals    []string
	// reused: pids whose process ended and whose pid now runs another one.
	reused map[int]bool
}

func (f *fakeProcesses) ticks(pid int) uint64 {
	if f.reused[pid] {
		return uint64(9000 + pid)
	}
	return uint64(1000 + pid)
}

// fakeHooks points the package's process functions at the current fake. It
// is installed once, before setup opens the manager: the manager's own reaper
// reads those functions from its goroutine, so a test that replaced them after
// Open raced it (go test -race failed the Fleet release of 2026-11-30).
type fakeHooks struct {
	mu     sync.Mutex
	f      *fakeProcesses
	signal func(pid int, kill bool) error
}

func installFakeHooks(t *testing.T) *fakeHooks {
	t.Helper()
	scan, signal, exists, grace, kill, start := scanAppProcesses, signalStray, strayExists, strayGrace, strayKillWait, strayStartTicks
	// Registered before setup's Close, so it runs after the manager has stopped.
	t.Cleanup(func() {
		scanAppProcesses, signalStray, strayExists, strayGrace, strayKillWait, strayStartTicks = scan, signal, exists, grace, kill, start
	})
	h := &fakeHooks{}
	strayGrace, strayKillWait = 200*time.Millisecond, 200*time.Millisecond
	strayStartTicks = func(pid int) (uint64, error) {
		if f := h.current(); f != nil {
			return f.startTicks(pid)
		}
		return 0, errProcessGone
	}
	scanAppProcesses = func(string) (processTable, error) {
		if f := h.current(); f != nil {
			return f.scan(), nil
		}
		return processTable{}, nil
	}
	signalStray = func(pid int, kill bool) error {
		h.mu.Lock()
		f, override := h.f, h.signal
		h.mu.Unlock()
		if override != nil {
			return override(pid, kill)
		}
		if f != nil {
			return f.signalOne(pid, kill)
		}
		return nil
	}
	strayExists = func(pid int) bool {
		if f := h.current(); f != nil {
			return f.isAlive(pid)
		}
		return false
	}
	return h
}

func (h *fakeHooks) current() *fakeProcesses {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.f
}

// use makes f the processes the hooks report.
func (h *fakeHooks) use(f *fakeProcesses) {
	h.mu.Lock()
	h.f = f
	h.mu.Unlock()
}

// setSignal replaces how a stray is signalled; nil goes back to the fake's.
func (h *fakeHooks) setSignal(fn func(pid int, kill bool) error) {
	h.mu.Lock()
	h.signal = fn
	h.mu.Unlock()
}

func (f *fakeProcesses) startTicks(pid int) (uint64, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if !f.alive[pid] && !f.reused[pid] {
		return 0, errProcessGone
	}
	return f.ticks(pid), nil
}

func (f *fakeProcesses) scan() processTable {
	f.mu.Lock()
	defer f.mu.Unlock()
	out := processTable{parent: f.table.parent, group: f.table.group}
	for _, p := range f.table.apps {
		if f.alive[p.PID] {
			if p.Start == 0 {
				p.Start = f.ticks(p.PID)
			}
			out.apps = append(out.apps, p)
		}
	}
	return out
}

func (f *fakeProcesses) signalOne(pid int, kill bool) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	name := "TERM"
	if kill {
		name = "KILL"
	}
	f.signals = append(f.signals, name+":"+itoa(pid))
	if kill || !f.ignoreTERM[pid] {
		f.alive[pid] = false
	}
	return nil
}

func (f *fakeProcesses) isAlive(pid int) bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.alive[pid]
}

func itoa(n int) string {
	return string(rune('0'+n/100%10)) + string(rune('0'+n/10%10)) + string(rune('0'+n%10))
}

func (f *fakeProcesses) sent() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	out := append([]string{}, f.signals...)
	sort.Strings(out)
	return out
}

// A running instance keeps its recorded leader, its group and processes that
// left it (a daemonized server); a backend the node started and lost track of
// is ended (SIGKILL after the grace for one that ignores SIGTERM), and so is
// every process of a stopped instance.
func TestReapStraysKeepsRecordedProcessesAndEndsTheRest(t *testing.T) {
	hooks := installFakeHooks(t)
	m, f, d := setup(t)
	if op := submit(t, m, d, "install", "install", "s", 0); op.State != "succeeded" {
		t.Fatal(op)
	}
	if op := submit(t, m, d, "start", "start", "s", 0); op.State != "succeeded" {
		t.Fatal(op)
	}
	running := m.instanceID(d, "s")
	leader, self := 50, os.Getpid()
	m.update(func() { m.ledger.Instances[running].Resources[0].PID = leader })
	_ = f
	other := "0123456789abcdef0123456789abcdef"
	procs := &fakeProcesses{
		table: processTable{
			parent: map[int]int{leader: self, 101: leader, 102: 101, 103: self + 7, 200: self, 201: self, 300: self + 7},
			group:  map[int]int{leader: leader, 101: leader, 102: 102, 103: 103, 200: 200, 201: 201, 300: 300},
			apps: []appProcess{{leader, running, "backend", 0}, {101, running, "backend", 0}, {102, running, "backend", 0},
				{103, running, "backend", 0}, {200, running, "backend", 0}, {201, running, "backend", 0}, {300, other, "backend", 0}},
		},
		alive:      map[int]bool{leader: true, 101: true, 102: true, 103: true, 200: true, 201: true, 300: true},
		ignoreTERM: map[int]bool{201: true},
	}
	hooks.use(procs)
	m.serial.Lock()
	err := m.reapStrays(context.Background(), running)
	m.serial.Unlock()
	if err != nil {
		t.Fatal(err)
	}
	got := procs.sent()
	want := []string{"KILL:201", "TERM:200", "TERM:201"}
	if len(got) != len(want) || got[0] != want[0] || got[1] != want[1] || got[2] != want[2] {
		t.Fatal("signals", got)
	}
	for _, pid := range []int{leader, 101, 102, 103, 300} {
		if !procs.isAlive(pid) {
			t.Fatal("ended a process it had to keep (or another instance's)", pid)
		}
	}
	m.serial.Lock()
	err = m.reapStrays(context.Background(), "")
	m.serial.Unlock()
	if err != nil || procs.isAlive(300) {
		t.Fatal("stopped instance's process kept", err)
	}
}

// A start never runs beside a process of an earlier generation: the stray is
// ended first, and one that cannot be ended fails the start.
func TestStartEndsStrayOfEarlierGenerationFirst(t *testing.T) {
	hooks := installFakeHooks(t)
	m, _, d := setup(t)
	submit(t, m, d, "install", "install", "s", 0)
	id := m.instanceID(d, "s")
	procs := &fakeProcesses{
		table: processTable{parent: map[int]int{400: 1}, group: map[int]int{400: 400},
			apps: []appProcess{{400, id, "backend", 0}}},
		alive: map[int]bool{400: true}, ignoreTERM: map[int]bool{},
	}
	hooks.use(procs)
	if op := submit(t, m, d, "start", "start", "s", 0); op.State != "succeeded" {
		t.Fatal(op)
	}
	if procs.isAlive(400) {
		t.Fatal("start ran beside a stray of its instance")
	}
	submit(t, m, d, "stop", "stop", "s", 1)
	procs.mu.Lock()
	procs.alive[400], procs.ignoreTERM[400] = true, true
	procs.mu.Unlock()
	hooks.setSignal(func(pid int, kill bool) error { return nil }) // cannot be ended
	if op := submit(t, m, d, "start2", "start", "s", 2); op.State != "failed" {
		t.Fatal("started beside a live stray", op.State)
	}
}

// A stray that ignores SIGTERM and exits during the grace, its pid taken by
// another process: the SIGKILL after the grace is not sent to that pid
// (Fast Agent check 1), and the reap succeeds.
func TestReapStraysNeverSignalsAReusedPid(t *testing.T) {
	hooks := installFakeHooks(t)
	m, _, d := setup(t)
	submit(t, m, d, "install", "install", "s", 0)
	id := m.instanceID(d, "s")
	procs := &fakeProcesses{
		table: processTable{parent: map[int]int{500: 1}, group: map[int]int{500: 500},
			apps: []appProcess{{500, id, "backend", 0}}},
		alive: map[int]bool{500: true}, ignoreTERM: map[int]bool{500: true}, reused: map[int]bool{},
	}
	hooks.use(procs)
	hooks.setSignal(func(pid int, kill bool) error {
		err := procs.signalOne(pid, kill)
		if !kill {
			// It exits after the TERM after all; a new process gets its pid.
			procs.mu.Lock()
			procs.reused[pid] = true
			procs.mu.Unlock()
		}
		return err
	})
	m.serial.Lock()
	err := m.reapStrays(context.Background(), "")
	m.serial.Unlock()
	if err != nil {
		t.Fatal(err)
	}
	if got := procs.sent(); len(got) != 1 || got[0] != "TERM:500" {
		t.Fatal("signals", got)
	}
	// A process whose start time could not be read is never signalled.
	procs.mu.Lock()
	procs.table.apps[0].Start = 0
	procs.mu.Unlock()
	if sameStray(appProcess{PID: 500}) {
		t.Fatal("an unidentified process counts as the stray")
	}
}

var _ = filepath.Join
