package e2e_test

import (
	"archive/tar"
	"bufio"
	"compress/gzip"
	"crypto/sha256"
	"encoding/hex"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestV2RunFileCwdAutoTildeAndTypoGuards(t *testing.T) {
	env := setupRunEnv(t)
	projDir := filepath.Join(env.homeDir, "projects", "demo")
	if err := os.MkdirAll(projDir, 0o755); err != nil {
		t.Fatalf("mkdir: %v", err)
	}

	if _, errOut, code := env.runDevctl(nil, "status"); code != 0 {
		t.Fatalf("status failed: %s", string(errOut))
	}

	taskFile := filepath.Join(t.TempDir(), ".task.sh")
	script := "printf '%s|single\"double\"%s' \"$PWD\" \"$USER\"\n"
	_ = os.WriteFile(taskFile, []byte(script), 0o600)

	out, errOut, code := env.runDevctl(nil, "run", "-C", "projects/demo", "-f", taskFile)
	if code != 0 {
		t.Fatalf("devctl run -C -f failed (%d): %s", code, string(errOut))
	}
	if !strings.HasPrefix(string(out), projDir+"|single\"double\"") {
		t.Fatalf("unexpected run -f output: %q", string(out))
	}

	pyFile := filepath.Join(t.TempDir(), "check.py")
	_ = os.WriteFile(pyFile, []byte("import os, sys\nprint(os.getcwd() + '|' + sys.argv[1])\n"), 0o600)
	pyOut, pyErr, pyCode := env.runDevctl(nil, "run", "-C", "projects/demo", "-f", pyFile, "--", "pyarg")
	if pyCode != 0 || strings.TrimSpace(string(pyOut)) != projDir+"|pyarg" {
		t.Fatalf("run -f .py failed: code=%d out=%q err=%q", pyCode, string(pyOut), string(pyErr))
	}

	cHome, _ := os.UserHomeDir()
	out2, errOut2, code2 := env.runDevctl(nil, "-C", filepath.Join(cHome, "projects", "demo"), "-f", taskFile)
	if code2 != 0 || !strings.HasPrefix(string(out2), projDir+"|") {
		t.Fatalf("auto-tilde top-level run failed: code=%d out=%q err=%q", code2, string(out2), string(errOut2))
	}

	_, typoErr, typoCode := env.runDevctl(nil, "jobs")
	if typoCode != 2 || !strings.Contains(string(typoErr), "job list") {
		t.Fatalf("expected exit 2 with 'job list' hint for 'devctl jobs', got code=%d err=%q", typoCode, string(typoErr))
	}
	_, flagErr, flagCode := env.runDevctl(nil, "--bogus-flag")
	if flagCode != 2 || !strings.Contains(string(flagErr), "unknown option") {
		t.Fatalf("expected exit 2 for unknown flag, got code=%d err=%q", flagCode, string(flagErr))
	}
}

func TestV2PooledArtifactsMultiPullConflictSafeSyncAndDelete(t *testing.T) {
	env := setupArtifactEnv(t)

	_, errOut, code := env.execDevctl("status")
	if code != 0 {
		t.Fatalf("status failed: %s", errOut)
	}
	var stateDir string
	for _, kv := range env.clientEnv {
		if strings.HasPrefix(kv, "DEVCTL_STATE_DIR=") {
			stateDir = strings.TrimPrefix(kv, "DEVCTL_STATE_DIR=")
		}
	}
	sockInfoBefore, err := os.Stat(filepath.Join(stateDir, "pool.sock"))
	if err != nil {
		t.Fatalf("expected pool.sock: %v", err)
	}

	srcDir := filepath.Join(t.TempDir(), "sync-repo")
	_ = os.MkdirAll(srcDir, 0o755)
	fA := filepath.Join(srcDir, "a.txt")
	fB := filepath.Join(srcDir, "b.txt")
	_ = os.WriteFile(fA, []byte("alpha-v1\n"), 0o644)
	_ = os.WriteFile(fB, []byte("beta-v1\n"), 0o644)

	if _, errOut, code = env.execDevctl("sync", srcDir, "repo"); code != 0 {
		t.Fatalf("initial sync failed: %s", errOut)
	}

	multiDst := filepath.Join(t.TempDir(), "multi-pulled")
	if _, errOut, code = env.execDevctl("pull", "repo/a.txt", "repo/b.txt", multiDst); code != 0 {
		t.Fatalf("multi-file pull failed: %s", errOut)
	}
	gotA, _ := os.ReadFile(filepath.Join(multiDst, "a.txt"))
	gotB, _ := os.ReadFile(filepath.Join(multiDst, "b.txt"))
	if string(gotA) != "alpha-v1\n" || string(gotB) != "beta-v1\n" {
		t.Fatalf("unexpected multi-pull contents: %q / %q", string(gotA), string(gotB))
	}

	sockInfoAfter, err := os.Stat(filepath.Join(stateDir, "pool.sock"))
	if err != nil || !os.SameFile(sockInfoBefore, sockInfoAfter) {
		t.Fatalf("expected push/pull/sync to reuse existing pool.sock")
	}

	remoteA := filepath.Join(env.homeDir, "repo", "a.txt")
	_ = os.WriteFile(remoteA, []byte("remote-hotfix\n"), 0o644)
	_ = os.WriteFile(fA, []byte("local-stale-edit\n"), 0o644)

	_, conflictErr, conflictCode := env.execDevctl("sync", srcDir, "repo")
	if conflictCode == 0 || !strings.Contains(conflictErr, "a.txt") {
		t.Fatalf("expected sync conflict on a.txt, got code=%d err=%q", conflictCode, conflictErr)
	}
	stillRemote, _ := os.ReadFile(remoteA)
	if string(stillRemote) != "remote-hotfix\n" {
		t.Fatalf("remote file was clobbered despite conflict check: %q", string(stillRemote))
	}

	if _, forceErr, forceCode := env.execDevctl("sync", "--force", srcDir, "repo"); forceCode != 0 {
		t.Fatalf("sync --force failed: %s", forceErr)
	}
	forcedRemote, _ := os.ReadFile(remoteA)
	if string(forcedRemote) != "local-stale-edit\n" {
		t.Fatalf("expected --force to overwrite remote, got %q", string(forcedRemote))
	}

	_ = os.Remove(fB)
	delOut, delErr, delCode := env.execDevctl("sync", "--delete", srcDir, "repo")
	if delCode != 0 || !strings.Contains(delOut, "deleted_files=1") {
		t.Fatalf("expected deleted_files=1 on sync --delete, code=%d out=%q err=%q", delCode, delOut, delErr)
	}
	if _, err := os.Stat(filepath.Join(env.homeDir, "repo", "b.txt")); !os.IsNotExist(err) {
		t.Fatalf("expected remote b.txt to be deleted")
	}
}

func TestV2RecoveryBundleAndSelfUpdate(t *testing.T) {
	bin := buildDevdBinary(t)
	workDir := t.TempDir()
	cfgPath := filepath.Join(workDir, "server-config.json")
	if out, err := exec.Command(bin, "init", "--config", cfgPath).CombinedOutput(); err != nil {
		t.Fatalf("init: %v\n%s", err, string(out))
	}
	baseURL := startDevdServer(t, bin, cfgPath)

	bundlePath := filepath.Join(workDir, "sandbox-bundle.tar.gz")
	bOut, err := exec.Command(
		bin, "bundle", "--config", cfgPath, "--base-url", baseURL,
		"--fallback-urls", "https://fb1.example:2053/, https://fb2.example/devd/",
		"--out", bundlePath,
	).CombinedOutput()
	if err != nil {
		t.Fatalf("devd bundle failed: %v\n%s", err, string(bOut))
	}
	bInfo, err := os.Stat(bundlePath)
	if err != nil || bInfo.Mode().Perm() != 0o600 {
		t.Fatalf("expected 0600 bundle archive, got info=%v err=%v", bInfo, err)
	}

	unpackDir := filepath.Join(workDir, "unpacked")
	extractTarGzForTest(t, bundlePath, unpackDir)
	bundledCfgRaw, err := os.ReadFile(filepath.Join(unpackDir, "devctl-bundle", "config.json"))
	if err != nil || !strings.Contains(string(bundledCfgRaw), `"https://fb1.example:2053"`) || !strings.Contains(string(bundledCfgRaw), `"https://fb2.example/devd"`) {
		t.Fatalf("expected fallback_urls in bundled config.json, err=%v raw=%s", err, string(bundledCfgRaw))
	}
	sandboxHome := filepath.Join(workDir, "sandbox-home")
	siteDir := filepath.Join(sandboxHome, "site-packages")
	_ = os.MkdirAll(sandboxHome, 0o700)

	instCmd := exec.Command("python3", filepath.Join(unpackDir, "devctl-bundle", "install.py"))
	instCmd.Env = append(os.Environ(), "HOME="+sandboxHome, "DEVCTL_NO_SELF_UPDATE=1", "DEVX_SITE_DIR="+siteDir)
	t.Cleanup(func() {
		stopCmd := exec.Command(filepath.Join(sandboxHome, ".local", "share", "devctl", "devctld"), "pool-stop")
		stopCmd.Env = append(os.Environ(), "HOME="+sandboxHome)
		_ = stopCmd.Run()
	})
	instOut, err := instCmd.CombinedOutput()
	if err != nil || !strings.Contains(string(instOut), "ttl_remaining=static") {
		t.Fatalf("bundle install.py failed: err=%v out=%s", err, string(instOut))
	}
	if _, err := os.Stat(filepath.Join(siteDir, "devx.py")); err != nil {
		t.Fatalf("expected devx.py installed by bundle: %v", err)
	}

	customClientBin := filepath.Join(workDir, "devctl-v2-next")
	origDevctl := filepath.Join(filepath.Dir(bin), "devctl")
	origBytes, err := os.ReadFile(origDevctl)
	if err != nil {
		t.Fatalf("read devctl: %v", err)
	}
	nextBytes := append(append([]byte(nil), origBytes...), []byte("DEVD_V2_META")...)
	if err := os.WriteFile(customClientBin, nextBytes, 0o700); err != nil {
		t.Fatalf("write next client bin: %v", err)
	}
	wantNextSum := sha256.Sum256(nextBytes)
	wantNextHex := hex.EncodeToString(wantNextSum[:])

	updSrvCmd := exec.Command(bin, "serve", "--config", cfgPath, "--listen", "127.0.0.1:0")
	updSrvCmd.Env = append(os.Environ(), "DEVD_CLIENT_BIN="+customClientBin)
	stdout, _ := updSrvCmd.StdoutPipe()
	if err := updSrvCmd.Start(); err != nil {
		t.Fatalf("start update server: %v", err)
	}
	t.Cleanup(func() {
		_ = updSrvCmd.Process.Kill()
		_ = updSrvCmd.Wait()
	})
	var buf [256]byte
	n, _ := stdout.Read(buf[:])
	updURL := "http://" + strings.TrimSpace(strings.TrimPrefix(strings.Split(string(buf[:n]), "\n")[0], "LISTENING "))

	tok, _ := issueToken(t, bin, cfgPath, "1h")
	updClientBin := filepath.Join(workDir, "installed-devctl")
	_ = os.WriteFile(updClientBin, origBytes, 0o700)
	updCfg := filepath.Join(workDir, "upd-client.json")
	_ = os.WriteFile(updCfg, []byte(`{"base_url":"`+updURL+`","token":"`+tok+`"}`), 0o600)
	updState := filepath.Join(workDir, "upd-state")
	updEnv := append(os.Environ(), "DEVCTL_CONFIG="+updCfg, "DEVCTL_STATE_DIR="+updState, "DEVX_SITE_DIR="+siteDir)
	t.Cleanup(func() {
		c := exec.Command(updClientBin, "pool-stop")
		c.Env = updEnv
		_ = c.Run()
	})

	sCmd := exec.Command(updClientBin, "status")
	sCmd.Env = updEnv
	if out, err := sCmd.CombinedOutput(); err != nil {
		t.Fatalf("status before self-update failed: %v\n%s", err, string(out))
	}

	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		curBytes, err := os.ReadFile(updClientBin)
		if err == nil {
			sum := sha256.Sum256(curBytes)
			if hex.EncodeToString(sum[:]) == wantNextHex {
				return
			}
		}
		time.Sleep(50 * time.Millisecond)
	}
	t.Fatalf("expected installed devctl binary to self-update to sha256=%s", wantNextHex)
}

func TestV2SubcommandHelpAndPullToSyncBaselineLoop(t *testing.T) {
	env := setupArtifactEnv(t)

	for _, sub := range []string{"status", "exec", "run", "push", "pull", "sync", "job", "install-sdk"} {
		out, errOut, code := env.execDevctl(sub, "--help")
		if code != 0 || !strings.Contains(out, "Usage:") {
			t.Fatalf("devctl %s --help failed: code=%d out=%q err=%q", sub, code, out, errOut)
		}
	}

	remoteApp := filepath.Join(env.homeDir, "seeded-app")
	_ = os.MkdirAll(remoteApp, 0o755)
	_ = os.WriteFile(filepath.Join(remoteApp, "keep.go"), []byte("package app\n"), 0o644)
	_ = os.WriteFile(filepath.Join(remoteApp, "drop.go"), []byte("package old\n"), 0o644)

	localWork := filepath.Join(t.TempDir(), "work")
	if _, errOut, code := env.execDevctl("pull", "seeded-app", localWork); code != 0 {
		t.Fatalf("pull directory failed: %s", errOut)
	}

	_ = os.Remove(filepath.Join(localWork, "drop.go"))
	sOut, sErr, sCode := env.execDevctl("sync", "--delete", localWork, "seeded-app")
	if sCode != 0 || !strings.Contains(sOut, "deleted_files=1") {
		t.Fatalf("expected first sync after pull to delete drop.go, code=%d out=%q err=%q", sCode, sOut, sErr)
	}
	if _, err := os.Stat(filepath.Join(remoteApp, "drop.go")); !os.IsNotExist(err) {
		t.Fatalf("expected remote drop.go to be removed")
	}

	localWork2 := filepath.Join(t.TempDir(), "work2")
	if _, errOut, code := env.execDevctl("pull", "seeded-app", localWork2); code != 0 {
		t.Fatalf("2nd pull failed: %s", errOut)
	}
	_ = os.WriteFile(filepath.Join(remoteApp, "keep.go"), []byte("package remote_edit\n"), 0o644)
	_ = os.WriteFile(filepath.Join(localWork2, "keep.go"), []byte("package local_edit\n"), 0o644)
	_, cErr, cCode := env.execDevctl("sync", localWork2, "seeded-app")
	if cCode == 0 || !strings.Contains(cErr, "keep.go") {
		t.Fatalf("expected conflict on first sync after pull, got code=%d err=%q", cCode, cErr)
	}
}

func TestV2DevxZeroArgModuleRunner(t *testing.T) {
	env := setupRunEnv(t)
	projDir := filepath.Join(env.homeDir, "projects", "sdk-app")
	_ = os.MkdirAll(projDir, 0o755)

	siteDir := filepath.Join(t.TempDir(), "site")
	_, errOut, code := env.runDevctl(nil, "install-sdk", "--target-dir", siteDir)
	if code != 0 {
		t.Fatalf("install-sdk failed (%d): %s", code, string(errOut))
	}

	taskDir := t.TempDir()
	devxEnv := append(append([]string(nil), env.clientEnv...),
		"PYTHONPATH="+siteDir,
		"DEVCTL_BIN="+env.devctl,
	)
	runDevx := func() (string, int) {
		cmd := exec.Command("python3", "-m", "devx")
		cmd.Dir = taskDir
		cmd.Env = devxEnv
		out, err := cmd.CombinedOutput()
		rc := 0
		if err != nil {
			if ee, ok := err.(*exec.ExitError); ok {
				rc = ee.ExitCode()
			} else {
				t.Fatalf("python3 -m devx: %v", err)
			}
		}
		return string(out), rc
	}

	emptyOut, rc := runDevx()
	if rc != 0 || !strings.Contains(emptyOut, "ok=true") || !strings.Contains(emptyOut, "devx.job_start(") {
		t.Fatalf("unexpected empty devx output (rc=%d): %s", rc, emptyOut)
	}

	helperPy := filepath.Join(taskDir, "inspect_mod.py")
	_ = os.WriteFile(helperPy, []byte("import os, sys\nprint('PY_OK|' + os.getcwd() + '|' + sys.argv[1])\n"), 0o600)
	localSync := filepath.Join(taskDir, "src")
	_ = os.MkdirAll(localSync, 0o755)
	_ = os.WriteFile(filepath.Join(localSync, "hello.txt"), []byte("from-devx\n"), 0o644)

	// Verify real-time streaming (line arrives well before sleep completes) & raw non-UTF-8 byte tolerance
	streamMailbox := "import devx\n" +
		"res = devx.py(\"import sys, time\\nsys.stdout.buffer.write(b'FIRST_LINE_LIVE\\\\xff\\\\n')\\nsys.stdout.buffer.flush()\\ntime.sleep(1.4)\\nprint('SECOND_LINE_DONE')\\n\")\n" +
		"assert 'SECOND_LINE_DONE' in res.stdout\n" +
		"devx.py('" + helperPy + "', args=['arg1'], cwd='projects/sdk-app')\n" +
		"devx.sync('" + localSync + "', 'projects/sdk-app')\n"
	_ = os.WriteFile(filepath.Join(taskDir, ".devx.py"), []byte(streamMailbox), 0o600)

	streamCmd := exec.Command("python3", "-m", "devx")
	streamCmd.Dir = taskDir
	streamCmd.Env = devxEnv
	pipeOut, err := streamCmd.StdoutPipe()
	if err != nil {
		t.Fatalf("stdout pipe: %v", err)
	}
	streamCmd.Stderr = os.Stderr
	tStart := time.Now()
	if err := streamCmd.Start(); err != nil {
		t.Fatalf("start devx: %v", err)
	}
	rd := bufio.NewReader(pipeOut)
	firstLine, err := rd.ReadString('\n')
	firstElapsed := time.Since(tStart)
	restBytes, _ := io.ReadAll(rd)
	if err := streamCmd.Wait(); err != nil {
		t.Fatalf("devx streaming run failed: %v (first=%q rest=%q)", err, firstLine, string(restBytes))
	}
	if !strings.HasPrefix(firstLine, "FIRST_LINE_LIVE") || firstElapsed > 1100*time.Millisecond {
		t.Fatalf("expected live streaming before 1.4s sleep finished; got elapsed=%v line=%q", firstElapsed, firstLine)
	}
	if !strings.Contains(string(restBytes), "PY_OK|"+projDir+"|arg1") {
		t.Fatalf("missing helperPy output in rest=%q", string(restBytes))
	}
	syncedBytes, err := os.ReadFile(filepath.Join(projDir, "hello.txt"))
	if err != nil || string(syncedBytes) != "from-devx\n" {
		t.Fatalf("expected hello.txt synced via devx, err=%v got=%q", err, string(syncedBytes))
	}
}

func extractTarGzForTest(t *testing.T, archivePath, dstDir string) {
	t.Helper()
	f, err := os.Open(archivePath)
	if err != nil {
		t.Fatalf("open archive: %v", err)
	}
	defer f.Close()
	gz, err := gzip.NewReader(f)
	if err != nil {
		t.Fatalf("gzip reader: %v", err)
	}
	defer gz.Close()
	tr := tar.NewReader(gz)
	for {
		hdr, err := tr.Next()
		if err == io.EOF {
			return
		}
		if err != nil {
			t.Fatalf("tar next: %v", err)
		}
		target := filepath.Join(dstDir, filepath.FromSlash(hdr.Name))
		_ = os.MkdirAll(filepath.Dir(target), 0o755)
		out, err := os.OpenFile(target, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, os.FileMode(hdr.Mode))
		if err != nil {
			t.Fatalf("create %s: %v", target, err)
		}
		_, _ = io.Copy(out, tr)
		_ = out.Close()
	}
}
