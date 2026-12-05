package jobs

import (
	"cmp"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"devd/internal/pathguard"
	"devd/internal/runner"
)

const (
	DefaultJobTimeoutSec     = 3600
	MaxJobTimeoutSec         = 86400
	MaxRetainedCompletedJobs = 50
	MaxRetainedAge           = 24 * time.Hour
	DefaultMaxLogReadBytes   = 262144
	MaxAllowedLogReadBytes   = 4 << 20
)

var ErrJobNotFound = errors.New("job not found")

type JobMeta struct {
	JobID          string `json:"job_id"`
	Label          string `json:"label,omitempty"`
	State          string `json:"state"`
	PID            int    `json:"pid"`
	ProcStartTicks uint64 `json:"proc_start_ticks,omitempty"`
	TimeoutSec     int    `json:"timeout_sec,omitempty"`
	ExitCode       *int   `json:"exit_code"`
	TimedOut       bool   `json:"timed_out"`
	CreatedAtMs    int64  `json:"created_at_ms"`
	DurationMs     int64  `json:"duration_ms"`
}

type jobEntry struct {
	mu        sync.Mutex
	seq       uint64
	dir       string
	meta      JobMeta
	startedAt time.Time
	proc      *runner.Process
	cancelCh  chan struct{}
	doneCh    chan struct{}
}

type Manager struct {
	guard   *pathguard.Guard
	rootDir string
	seqGen  atomic.Uint64

	mu   sync.RWMutex
	jobs map[string]*jobEntry
}

func NewManager(guard *pathguard.Guard) (*Manager, error) {
	root := filepath.Join(guard.HomeDir(), ".cache", "devd", "jobs")
	if err := os.MkdirAll(root, 0o700); err != nil {
		return nil, fmt.Errorf("create jobs dir: %w", err)
	}
	m := &Manager{
		guard:   guard,
		rootDir: root,
		jobs:    make(map[string]*jobEntry),
	}
	m.initFromDisk()
	return m, nil
}

func (m *Manager) Start(spec runner.Spec) (JobMeta, error) {
	prep, err := runner.PrepareSpec(m.guard, spec, DefaultJobTimeoutSec, MaxJobTimeoutSec)
	if err != nil {
		return JobMeta{}, err
	}
	jobID, err := generateJobID()
	if err != nil {
		return JobMeta{}, err
	}
	jobDir := filepath.Join(m.rootDir, jobID)
	if err := os.MkdirAll(jobDir, 0o700); err != nil {
		return JobMeta{}, err
	}
	outFile, err := os.OpenFile(filepath.Join(jobDir, "stdout.log"), os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		return JobMeta{}, err
	}
	errFile, err := os.OpenFile(filepath.Join(jobDir, "stderr.log"), os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		_ = outFile.Close()
		return JobMeta{}, err
	}
	now := time.Now()
	proc, err := runner.StartProcessGroup(prep, outFile, errFile)
	if err != nil {
		_ = outFile.Close()
		_ = errFile.Close()
		_ = os.RemoveAll(jobDir)
		return JobMeta{}, err
	}

	meta := JobMeta{
		JobID:       jobID,
		Label:       prep.Label,
		State:       "running",
		PID:         proc.PID,
		CreatedAtMs: now.UnixMilli(),
	}
	meta.ProcStartTicks, _, _ = readProcStartTicks(proc.PID)
	meta.TimeoutSec = int(prep.Timeout.Seconds())
	entry := &jobEntry{
		seq:       m.seqGen.Add(1),
		dir:       jobDir,
		meta:      meta,
		startedAt: now,
		proc:      proc,
		cancelCh:  make(chan struct{}),
		doneCh:    make(chan struct{}),
	}
	_ = writeMetaAtomic(jobDir, meta)

	m.mu.Lock()
	m.jobs[jobID] = entry
	m.mu.Unlock()

	go m.supervise(entry, prep.Timeout, outFile, errFile)
	return meta, nil
}

func (m *Manager) supervise(e *jobEntry, timeout time.Duration, outFile, errFile *os.File) {
	timer := time.NewTimer(timeout)
	defer timer.Stop()

	state := "succeeded"
	timedOut := false
	select {
	case <-e.proc.Done():
	case <-timer.C:
		timedOut = true
		state = "timed_out"
		e.proc.Terminate(runner.TerminationGrace)
	case <-e.cancelCh:
		state = "canceled"
		e.proc.Terminate(runner.TerminationGrace)
	}

	code := e.proc.ExitCode(timedOut)
	if state == "succeeded" && code != 0 {
		state = "failed"
	}
	_ = outFile.Close()
	_ = errFile.Close()

	e.mu.Lock()
	e.meta.State = state
	e.meta.TimedOut = timedOut
	e.meta.ExitCode = &code
	e.meta.DurationMs = time.Since(e.startedAt).Milliseconds()
	snapshot := e.meta
	e.mu.Unlock()

	_ = writeMetaAtomic(e.dir, snapshot)
	close(e.doneCh)
	m.evictOldCompleted()
}

func (m *Manager) List() []JobMeta {
	m.mu.RLock()
	entries := make([]*jobEntry, 0, len(m.jobs))
	for _, e := range m.jobs {
		entries = append(entries, e)
	}
	m.mu.RUnlock()

	slices.SortFunc(entries, func(a, b *jobEntry) int {
		if a.seq > b.seq {
			return -1
		}
		if a.seq < b.seq {
			return 1
		}
		return 0
	})
	out := make([]JobMeta, 0, len(entries))
	for _, e := range entries {
		out = append(out, e.snapshotMeta())
	}
	return out
}

func (e *jobEntry) snapshotMeta() JobMeta {
	e.mu.Lock()
	defer e.mu.Unlock()
	cp := e.meta
	if cp.State == "running" {
		cp.DurationMs = time.Since(e.startedAt).Milliseconds()
	}
	return cp
}

type LogSlice struct {
	Meta       JobMeta
	Stdout     []byte
	NextStdout int64
	Stderr     []byte
	NextStderr int64
}

func (m *Manager) ReadJob(jobID string, outOff, errOff, maxBytes int64) (LogSlice, error) {
	entry, ok := m.lookup(jobID)
	if !ok {
		return LogSlice{}, ErrJobNotFound
	}
	if maxBytes <= 0 {
		maxBytes = DefaultMaxLogReadBytes
	}
	if maxBytes > MaxAllowedLogReadBytes {
		maxBytes = MaxAllowedLogReadBytes
	}
	meta := entry.snapshotMeta()
	outChunk, nextOut, err := readChunkAt(filepath.Join(entry.dir, "stdout.log"), outOff, maxBytes)
	if err != nil {
		return LogSlice{}, err
	}
	errChunk, nextErr, err := readChunkAt(filepath.Join(entry.dir, "stderr.log"), errOff, maxBytes)
	if err != nil {
		return LogSlice{}, err
	}
	return LogSlice{
		Meta:       meta,
		Stdout:     outChunk,
		NextStdout: nextOut,
		Stderr:     errChunk,
		NextStderr: nextErr,
	}, nil
}

func (m *Manager) Cancel(jobID string) (JobMeta, error) {
	entry, ok := m.lookup(jobID)
	if !ok {
		return JobMeta{}, ErrJobNotFound
	}
	entry.mu.Lock()
	alreadyDone := entry.meta.State != "running"
	if !alreadyDone {
		select {
		case <-entry.cancelCh:
		default:
			close(entry.cancelCh)
		}
	}
	entry.mu.Unlock()

	<-entry.doneCh
	return entry.snapshotMeta(), nil
}

func (m *Manager) lookup(jobID string) (*jobEntry, bool) {
	m.mu.RLock()
	defer m.mu.RUnlock()
	e, ok := m.jobs[jobID]
	return e, ok
}

func (m *Manager) evictOldCompleted() {
	cutoffMs := time.Now().Add(-MaxRetainedAge).UnixMilli()
	m.mu.Lock()
	var completed []*jobEntry
	for _, e := range m.jobs {
		meta := e.snapshotMeta()
		if meta.State != "running" {
			completed = append(completed, e)
		}
	}
	slices.SortFunc(completed, func(a, b *jobEntry) int {
		if a.seq < b.seq {
			return -1
		}
		if a.seq > b.seq {
			return 1
		}
		return 0
	})
	var toDelete []*jobEntry
	remaining := len(completed)
	for _, e := range completed {
		meta := e.snapshotMeta()
		if remaining > MaxRetainedCompletedJobs || meta.CreatedAtMs < cutoffMs {
			delete(m.jobs, meta.JobID)
			toDelete = append(toDelete, e)
			remaining--
		}
	}
	m.mu.Unlock()

	for _, e := range toDelete {
		_ = os.RemoveAll(e.dir)
	}
}

func readChunkAt(path string, offset, maxBytes int64) ([]byte, int64, error) {
	if offset < 0 {
		offset = 0
	}
	f, err := os.Open(path)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, offset, nil
		}
		return nil, offset, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || offset >= info.Size() {
		return nil, offset, err
	}
	toRead := info.Size() - offset
	if toRead > maxBytes {
		toRead = maxBytes
	}
	buf := make([]byte, toRead)
	n, readErr := f.ReadAt(buf, offset)
	if readErr != nil && !errors.Is(readErr, io.EOF) {
		return nil, offset, readErr
	}
	return buf[:n], offset + int64(n), nil
}

func generateJobID() (string, error) {
	rnd := make([]byte, 3)
	if _, err := rand.Read(rnd); err != nil {
		return "", err
	}
	return fmt.Sprintf("job_%s_%s", time.Now().UTC().Format("20060102"), hex.EncodeToString(rnd)), nil
}

func writeMetaAtomic(dir string, meta JobMeta) error {
	raw, err := json.MarshalIndent(meta, "", "  ")
	if err != nil {
		return err
	}
	tmp := filepath.Join(dir, "meta.json.tmp")
	if err := os.WriteFile(tmp, raw, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, filepath.Join(dir, "meta.json"))
}

func readProcStartTicks(pid int) (ticks uint64, zombie bool, ok bool) {
	if pid <= 0 {
		return 0, false, false
	}
	raw, err := os.ReadFile(filepath.Join("/proc", strconv.Itoa(pid), "stat"))
	if err != nil {
		return 0, false, false
	}
	return parseProcStat(string(raw))
}

func parseProcStat(raw string) (ticks uint64, zombie bool, ok bool) {
	idx := strings.LastIndex(raw, ") ")
	if idx < 0 {
		return 0, false, false
	}
	f := strings.Fields(raw[idx+2:])
	if len(f) <= 19 {
		return 0, false, false
	}
	ticks, err := strconv.ParseUint(f[19], 10, 64)
	return ticks, f[0] == "Z" || f[0] == "X", err == nil
}

func (m *Manager) initFromDisk() {
	type diskJob struct {
		dir  string
		meta JobMeta
	}
	entries, _ := os.ReadDir(m.rootDir)
	var loaded []diskJob
	for _, ent := range entries {
		if !ent.IsDir() {
			continue
		}
		dir := filepath.Join(m.rootDir, ent.Name())
		var meta JobMeta
		if raw, err := os.ReadFile(filepath.Join(dir, "meta.json")); err == nil && json.Unmarshal(raw, &meta) == nil && meta.JobID != "" {
			loaded = append(loaded, diskJob{dir: dir, meta: meta})
		}
	}
	slices.SortFunc(loaded, func(a, b diskJob) int {
		return cmp.Or(cmp.Compare(a.meta.CreatedAtMs, b.meta.CreatedAtMs), cmp.Compare(filepath.Base(a.dir), filepath.Base(b.dir)))
	})
	var survivors []*jobEntry
	for _, item := range loaded {
		if e := m.restoreJob(item.dir, item.meta); e != nil {
			survivors = append(survivors, e)
		}
	}
	m.evictOldCompleted()
	for _, e := range survivors {
		tSec := cmp.Or(max(0, e.meta.TimeoutSec), DefaultJobTimeoutSec)
		go m.superviseRecovered(e, max(100*time.Millisecond, time.Duration(tSec)*time.Second-time.Since(e.startedAt)))
	}
}

func (m *Manager) restoreJob(dir string, meta JobMeta) *jobEntry {
	e := &jobEntry{seq: m.seqGen.Add(1), dir: dir, meta: meta, startedAt: time.UnixMilli(meta.CreatedAtMs), cancelCh: make(chan struct{}), doneCh: make(chan struct{})}
	m.jobs[meta.JobID] = e
	if meta.State == "running" && isRecoveredProcAlive(meta.PID, meta.ProcStartTicks) {
		return e
	}
	if meta.State == "running" {
		e.meta.State = "interrupted"
		e.meta.DurationMs = max(0, time.Now().UnixMilli()-meta.CreatedAtMs)
		_ = writeMetaAtomic(dir, e.meta)
	}
	close(e.doneCh)
	return nil
}

func isRecoveredProcAlive(pid int, expectedTicks uint64) bool {
	if pid <= 1 || syscall.Kill(pid, 0) != nil {
		return false
	}
	ticks, zombie, ok := readProcStartTicks(pid)
	return ok && !zombie && (expectedTicks == 0 || ticks == expectedTicks)
}

func (m *Manager) superviseRecovered(e *jobEntry, remaining time.Duration) {
	e.mu.Lock()
	pid, ticks := e.meta.PID, e.meta.ProcStartTicks
	e.mu.Unlock()
	timer, ticker := time.NewTimer(remaining), time.NewTicker(150*time.Millisecond)
	defer timer.Stop()
	defer ticker.Stop()
	state, code, timedOut := "succeeded", 0, false
loop:
	for {
		select {
		case <-e.cancelCh:
			terminateProcessGroup(pid, runner.TerminationGrace)
			state, code = "canceled", 128+int(syscall.SIGTERM)
			break loop
		case <-timer.C:
			terminateProcessGroup(pid, runner.TerminationGrace)
			state, code, timedOut = "timed_out", 124, true
			break loop
		case <-ticker.C:
			if !isRecoveredProcAlive(pid, ticks) {
				break loop
			}
		}
	}
	e.mu.Lock()
	e.meta.State, e.meta.TimedOut, e.meta.ExitCode = state, timedOut, &code
	e.meta.DurationMs = max(0, time.Since(e.startedAt).Milliseconds())
	snapshot := e.meta
	e.mu.Unlock()
	_ = writeMetaAtomic(e.dir, snapshot)
	close(e.doneCh)
	m.evictOldCompleted()
}

func terminateProcessGroup(pid int, grace time.Duration) {
	if pid <= 1 || errors.Is(syscall.Kill(-pid, syscall.SIGTERM), syscall.ESRCH) {
		return
	}
	for dl := time.Now().Add(grace); time.Now().Before(dl); time.Sleep(20 * time.Millisecond) {
		if syscall.Kill(-pid, 0) != nil {
			return
		}
	}
	_ = syscall.Kill(-pid, syscall.SIGKILL)
	for dl := time.Now().Add(100 * time.Millisecond); time.Now().Before(dl) && syscall.Kill(-pid, 0) == nil; time.Sleep(20 * time.Millisecond) {
	}
}
