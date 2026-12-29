package main

import (
	"crypto/sha256"
	"encoding/hex"
	"flag"
	"fmt"
	"net"
	"net/http"
	"os"
	"strings"
	"time"

	"devd/internal/artifacts"
	"devd/internal/audit"
	"devd/internal/auth"
	"devd/internal/clientembed"
	"devd/internal/config"
	"devd/internal/jobs"
	"devd/internal/patch"
	"devd/internal/pathguard"
	"devd/internal/runner"
)

func main() {
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintf(os.Stderr, "devd: %v\n", err)
		os.Exit(1)
	}
}

func run(args []string) error {
	if len(args) == 0 {
		return fmt.Errorf("usage: devd <init|serve|token|bundle|audit> [flags]")
	}
	switch args[0] {
	case "init":
		return runInit(args[1:])
	case "serve":
		return runServe(args[1:])
	case "token":
		return runToken(args[1:])
	case "bundle":
		return runBundle(args[1:])
	case "audit":
		return runAudit(args[1:])
	default:
		return fmt.Errorf("unknown subcommand %q", args[0])
	}
}

func resolveConfigPath(explicit string) (string, error) {
	if explicit != "" {
		return explicit, nil
	}
	return config.DefaultPath()
}

func runInit(args []string) error {
	fs := flag.NewFlagSet("init", flag.ContinueOnError)
	cfgFlag := fs.String("config", "", "path to config.json")
	if err := fs.Parse(args); err != nil {
		return err
	}
	cfgPath, err := resolveConfigPath(*cfgFlag)
	if err != nil {
		return err
	}
	if _, err := config.Init(cfgPath); err != nil {
		return err
	}
	fmt.Printf("initialized %s\n", cfgPath)
	return nil
}

func runToken(args []string) error {
	if len(args) == 0 {
		return fmt.Errorf("usage: devd token <issue|rotate|static> [flags]")
	}
	switch args[0] {
	case "issue":
		return runTokenIssue(args[1:])
	case "rotate":
		return runTokenRotate(args[1:])
	case "static":
		return runTokenStatic(args[1:])
	default:
		return fmt.Errorf("unknown token subcommand %q", args[0])
	}
}

func runTokenIssue(args []string) error {
	fs := flag.NewFlagSet("token issue", flag.ContinueOnError)
	cfgFlag := fs.String("config", "", "path to config.json")
	ttlFlag := fs.Duration("ttl", 12*time.Hour, "token lifetime (max 168h)")
	if err := fs.Parse(args); err != nil {
		return err
	}
	cfgPath, err := resolveConfigPath(*cfgFlag)
	if err != nil {
		return err
	}
	cfg, err := config.Load(cfgPath, true)
	if err != nil {
		return err
	}
	tok, err := auth.IssueToken(cfg.HMACSecretHex, *ttlFlag, time.Now())
	if err != nil {
		return err
	}
	fmt.Println(tok)
	return nil
}

func runTokenRotate(args []string) error {
	fs := flag.NewFlagSet("token rotate", flag.ContinueOnError)
	cfgFlag := fs.String("config", "", "path to config.json")
	if err := fs.Parse(args); err != nil {
		return err
	}
	cfgPath, err := resolveConfigPath(*cfgFlag)
	if err != nil {
		return err
	}
	cfg, err := config.Load(cfgPath, true)
	if err != nil {
		return err
	}
	newSecret, err := config.GenerateSecretHex()
	if err != nil {
		return err
	}
	cfg.HMACSecretHex = newSecret
	cfg.StaticTokenSHA256 = ""
	return config.Save(cfgPath, cfg)
}

func runTokenStatic(args []string) error {
	fs := flag.NewFlagSet("token static", flag.ContinueOnError)
	cfgFlag := fs.String("config", "", "path to config.json")
	if err := fs.Parse(args); err != nil {
		return err
	}
	cfgPath, err := resolveConfigPath(*cfgFlag)
	if err != nil {
		return err
	}
	cfg, err := config.Load(cfgPath, true)
	if err != nil {
		return err
	}
	hexStr, err := config.GenerateSecretHex()
	if err != nil {
		return err
	}
	key := "dvk1_" + hexStr
	sum := sha256.Sum256([]byte(key))
	cfg.StaticTokenSHA256 = hex.EncodeToString(sum[:])
	if err := config.Save(cfgPath, cfg); err != nil {
		return err
	}
	fmt.Println(key)
	return nil
}

func runServe(args []string) error {
	fs := flag.NewFlagSet("serve", flag.ContinueOnError)
	cfgFlag := fs.String("config", "", "path to config.json")
	listenOverride := fs.String("listen", "", "override listen address")
	allowNonLoopback := fs.Bool("allow-non-loopback", false, "allow non-loopback bind")
	if err := fs.Parse(args); err != nil {
		return err
	}
	cfgPath, err := resolveConfigPath(*cfgFlag)
	if err != nil {
		return err
	}
	cfg, err := config.Load(cfgPath, *allowNonLoopback)
	if err != nil {
		return err
	}
	if *listenOverride != "" {
		cfg.Listen = *listenOverride
		if err := config.Validate(cfg, *allowNonLoopback); err != nil {
			return err
		}
	}
	guard, err := pathguard.New("", cfg.AllowedRoots)
	if err != nil {
		return err
	}
	jobMgr, err := jobs.NewManager(guard)
	if err != nil {
		return err
	}
	verifier, err := auth.NewDynamicVerifier(cfgPath, *allowNonLoopback)
	if err != nil {
		return err
	}
	ln, err := net.Listen("tcp", cfg.Listen)
	if err != nil {
		return fmt.Errorf("listen %s: %w", cfg.Listen, err)
	}
	fmt.Printf("LISTENING %s\n", ln.Addr().String())
	rec := audit.NewRecorder(audit.DefaultLogPath(), clientembed.ServerVersion)
	mux, err := buildMux(guard, jobMgr, cfg.IngressURLs)
	if err != nil {
		return err
	}
	handler := buildHTTPHandler(mux, verifier, rec)
	srv := &http.Server{
		Handler:           handler,
		ReadHeaderTimeout: 10 * time.Second,
		IdleTimeout:       90 * time.Second,
	}
	return srv.Serve(ln)
}

func buildHTTPHandler(mux http.Handler, verifier *auth.DynamicVerifier, rec *audit.Recorder) http.Handler {
	onDenial := func(d auth.DenialEvent) {
		rec.RecordAuthDenied(d.Status, d.Reason, d.PathClass, d.ClientIP)
	}
	authed := auth.MiddlewareWithAudit(verifier, onDenial, rec.Middleware(mux))
	return stripDevdPrefix(withUnauthHealthz(authed))
}

func withUnauthHealthz(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/healthz" {
			if r.Method != http.MethodGet && r.Method != http.MethodHead {
				auth.WriteError(w, http.StatusMethodNotAllowed, "ERR_METHOD_NOT_ALLOWED", "method not allowed")
				return
			}
			w.Header().Set("Content-Type", "application/json; charset=utf-8")
			w.WriteHeader(http.StatusOK)
			if r.Method == http.MethodGet {
				_, _ = w.Write([]byte("{\"ok\":true}\n"))
			}
			return
		}
		next.ServeHTTP(w, r)
	})
}

func buildMux(guard *pathguard.Guard, jobMgr *jobs.Manager, ingressURLs []string) (http.Handler, error) {
	mux := http.NewServeMux()
	art := artifacts.NewHandler(guard)
	spillDir := runner.DefaultSpillDir()
	if err := guard.AddNoWritePrefix(spillDir); err != nil {
		return nil, fmt.Errorf("protect spill dir %s: %w", spillDir, err)
	}
	if err := guard.AddReadOnlyPrefix(spillDir); err != nil {
		return nil, fmt.Errorf("allow read-only spill dir %s: %w", spillDir, err)
	}
	runs := runner.NewHandlerWithSpillDir(guard, spillDir)
	jb := jobs.NewHandler(jobMgr)
	pt := patch.NewHandlerWithSpillDir(guard, spillDir)
	mux.HandleFunc("GET /v1/health", clientembed.NewHealthHandler(ingressURLs))
	mux.HandleFunc("GET /v1/client", clientembed.HandleClient)
	mux.HandleFunc("PUT /v1/artifacts", art.HandlePut)
	mux.HandleFunc("GET /v1/artifacts", art.HandleGet)
	mux.Handle("POST /v1/runs", runs)
	mux.HandleFunc("POST /v1/jobs", jb.HandleCreate)
	mux.HandleFunc("GET /v1/jobs", jb.HandleList)
	mux.HandleFunc("GET /v1/jobs/{job_id}", jb.HandleGet)
	mux.HandleFunc("DELETE /v1/jobs/{job_id}", jb.HandleCancel)
	mux.HandleFunc("POST /v1/write", pt.HandleWrite)
	mux.HandleFunc("POST /v1/edit", pt.HandleEdit)
	mux.HandleFunc("GET /v1/read", pt.HandleRead)
	mux.HandleFunc("/", func(w http.ResponseWriter, _ *http.Request) {
		auth.WriteError(w, http.StatusNotFound, "ERR_NOT_FOUND", "route not found")
	})
	return mux, nil
}

func stripDevdPrefix(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/devd" || strings.HasPrefix(r.URL.Path, "/devd/") {
			r2 := r.Clone(r.Context())
			trimmed := strings.TrimPrefix(r.URL.Path, "/devd")
			if trimmed == "" {
				trimmed = "/"
			}
			r2.URL.Path = trimmed
			next.ServeHTTP(w, r2)
			return
		}
		next.ServeHTTP(w, r)
	})
}
