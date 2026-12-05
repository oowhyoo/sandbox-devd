package jobs

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"devd/internal/pathguard"
	"devd/internal/runner"
)

func TestProcStartTicksAndReloadRecovery(t *testing.T) {
	selfTicks, zombie, ok := readProcStartTicks(os.Getpid())
	if !ok || zombie || selfTicks == 0 {
		t.Fatalf("readProcStartTicks(self) = (%d, %v, %v)", selfTicks, zombie, ok)
	}
	if _, _, ok := readProcStartTicks(-1); ok {
		t.Fatal("expected invalid pid ok=false")
	}
	if tk, z, ok := parseProcStat("42 (a ) b) Z 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 987654321 0"); !ok || !z || tk != 987654321 {
		t.Fatalf("parseProcStat = (%d, %v, %v)", tk, z, ok)
	}
	home := t.TempDir()
	guard, _ := pathguard.New(home, []string{home})
	root, nowMs, zero := filepath.Join(home, ".cache", "devd", "jobs"), time.Now().UnixMilli(), 0
	seed := func(m JobMeta, out string) {
		d := filepath.Join(root, m.JobID)
		_ = os.MkdirAll(d, 0o700)
		_ = os.WriteFile(filepath.Join(d, "stdout.log"), []byte(out), 0o600)
		_ = writeMetaAtomic(d, m)
	}
	spawnSeed := func(id, sec string, timeoutSec int, ageMs int64, out string) {
		prep, err := runner.PrepareSpec(guard, runner.Spec{
			Argv: []string{"python3", "-c", "import time; time.sleep(" + sec + ")"},
		}, 60, 120)
		if err != nil {
			t.Fatal(err)
		}
		proc, err := runner.StartProcessGroup(prep, nil, nil, true)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { proc.Terminate(100 * time.Millisecond) })
		tk, _, _ := readProcStartTicks(proc.PID)
		seed(JobMeta{JobID: id, State: "running", PID: proc.PID, ProcStartTicks: tk, TimeoutSec: timeoutSec, CreatedAtMs: nowMs - ageMs}, out)
	}
	seed(JobMeta{JobID: "job_old", State: "succeeded", ExitCode: &zero, CreatedAtMs: nowMs - int64(25*time.Hour/time.Millisecond)}, "")
	seed(JobMeta{JobID: "job_a", State: "succeeded", ExitCode: &zero, CreatedAtMs: nowMs - 5000}, "out-a")
	seed(JobMeta{JobID: "job_b", State: "succeeded", ExitCode: &zero, CreatedAtMs: nowMs - 5000}, "out-b")
	seed(JobMeta{JobID: "job_dead", State: "running", PID: 99999999, ProcStartTicks: 11, CreatedAtMs: nowMs - 4000}, "")
	seed(JobMeta{JobID: "job_reused", State: "running", PID: os.Getpid(), ProcStartTicks: selfTicks + 999999, CreatedAtMs: nowMs - 3000}, "")
	spawnSeed("job_exit", "0.25", 30, 2000, "log-ok")
	spawnSeed("job_to", "30", 1, 950, "")
	spawnSeed("job_can", "30", 60, 500, "")
	mgr, err := NewManager(guard)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := mgr.ReadJob("job_old", 0, 0, 64); err != ErrJobNotFound {
		t.Fatalf("expected job_old evicted, got %v", err)
	}
	var ids []string
	for _, m := range mgr.List() {
		ids = append(ids, m.JobID)
	}
	if got, want := strings.Join(ids, ","), "job_can,job_to,job_exit,job_reused,job_dead,job_b,job_a"; got != want {
		t.Fatalf("order = %s, want %s", got, want)
	}
	st, err := mgr.Start(runner.Spec{Argv: []string{"python3", "-c", "import time; time.sleep(5)"}, TimeoutSec: 42})
	if err != nil || st.ProcStartTicks == 0 || st.TimeoutSec != 42 {
		t.Fatalf("Start meta = %+v, err=%v", st, err)
	}
	_, _ = mgr.Cancel(st.JobID)
	for _, id := range []string{"job_dead", "job_reused"} {
		var disk JobMeta
		b, _ := os.ReadFile(filepath.Join(root, id, "meta.json"))
		if _ = json.Unmarshal(b, &disk); disk.State != "interrupted" {
			t.Fatalf("%s disk state = %q", id, disk.State)
		}
	}
	if s, err := mgr.ReadJob("job_exit", 0, 0, 64); err != nil || string(s.Stdout) != "log-ok" {
		t.Fatalf("ReadJob = %q, %v", string(s.Stdout), err)
	}
	if cm, err := mgr.Cancel("job_can"); err != nil || cm.State != "canceled" || cm.ExitCode == nil || *cm.ExitCode != CanceledJobExitCode {
		t.Fatalf("Cancel = %+v, %v", cm, err)
	}
	for dl := time.Now().Add(4 * time.Second); time.Now().Before(dl); time.Sleep(50 * time.Millisecond) {
		s1, _ := mgr.ReadJob("job_exit", 0, 0, 16)
		s2, _ := mgr.ReadJob("job_to", 0, 0, 16)
		if s1.Meta.State == "succeeded" && *s1.Meta.ExitCode == 0 && s2.Meta.State == "timed_out" && s2.Meta.TimedOut && *s2.Meta.ExitCode == 124 {
			return
		}
	}
	t.Fatal("timed out waiting for recovered jobs")
}
