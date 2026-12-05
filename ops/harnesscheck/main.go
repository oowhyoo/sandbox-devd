package main

import (
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
)

const (
	maxCyclomatic = 15
	maxCognitive  = 15
	maxNesting    = 4
	maxParams     = 5
	warnFileLines = 500
	hardFileLines = 1000
)

const refactorHint = `REFACTOR RULE FOR AGENTS:
1. Do NOT edit linter/boundary config files, add unannotated ignore comments, or delete tests.
2. Do NOT split logic into meaningless sequential wrappers (e.g., processPart2).
3. Reduce cognitive complexity via early-return guard clauses, typed lookup tables/dispatch maps, or pure domain predicate functions with clear business names.`

var skeletonSlices = map[string]bool{
	"config":    true,
	"auth":      true,
	"pathguard": true,
}

var capabilitySlices = map[string]bool{
	"clientembed": true,
	"artifacts":   true,
	"runner":      true,
	"jobs":        true,
}

func main() {
	var errs []string
	var warns []string

	if err := checkGoMod("go.mod"); err != "" {
		errs = append(errs, err)
	}

	walkErr := filepath.WalkDir(".", func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.IsDir() {
			if strings.HasPrefix(d.Name(), ".") && path != "." {
				return filepath.SkipDir
			}
			return nil
		}
		if !strings.HasSuffix(path, ".go") {
			return nil
		}
		fWarns, fErrs := analyzeGoFile(path)
		warns = append(warns, fWarns...)
		errs = append(errs, fErrs...)
		return nil
	})
	if walkErr != nil {
		errs = append(errs, fmt.Sprintf("walk error: %v", walkErr))
	}

	for _, w := range warns {
		fmt.Fprintf(os.Stderr, "WARN: %s\n", w)
	}
	if len(errs) > 0 {
		for _, e := range errs {
			fmt.Fprintf(os.Stderr, "FAIL: %s\n", e)
		}
		fmt.Fprintln(os.Stderr, refactorHint)
		os.Exit(2)
	}
}

func checkGoMod(path string) string {
	raw, err := os.ReadFile(path)
	if err != nil {
		return fmt.Sprintf("cannot read %s: %v", path, err)
	}
	for _, line := range strings.Split(string(raw), "\n") {
		trimmed := strings.TrimSpace(line)
		if strings.HasPrefix(trimmed, "require ") || trimmed == "require (" {
			return "ADR-001 violation: go.mod contains external 'require' directive; devd must use Go stdlib only"
		}
	}
	return ""
}

func analyzeGoFile(path string) ([]string, []string) {
	var warns, errs []string
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, []string{fmt.Sprintf("%s: %v", path, err)}
	}
	lines := strings.Count(string(raw), "\n") + 1
	if lines > hardFileLines {
		errs = append(errs, fmt.Sprintf("%s: %d lines exceeds hard cap %d", path, lines, hardFileLines))
	} else if lines > warnFileLines {
		warns = append(warns, fmt.Sprintf("%s: %d lines exceeds soft warning %d", path, lines, warnFileLines))
	}

	fset := token.NewFileSet()
	file, err := parser.ParseFile(fset, path, raw, 0)
	if err != nil {
		return warns, append(errs, fmt.Sprintf("%s: parse error: %v", path, err))
	}

	errs = append(errs, checkImports(path, file)...)
	if strings.HasSuffix(path, "_test.go") {
		return warns, errs
	}
	for _, decl := range file.Decls {
		fn, ok := decl.(*ast.FuncDecl)
		if !ok || fn.Body == nil {
			continue
		}
		errs = append(errs, checkFuncMetrics(fset, fn)...)
	}
	return warns, errs
}

func checkImports(path string, file *ast.File) []string {
	srcSlice := internalSliceName(filepath.ToSlash(path))
	if srcSlice == "" {
		return nil
	}
	var errs []string
	for _, imp := range file.Imports {
		impPath := strings.Trim(imp.Path.Value, `"`)
		if msg := validateImportEdge(path, srcSlice, impPath); msg != "" {
			errs = append(errs, msg)
		}
	}
	return errs
}

func internalSliceName(slashPath string) string {
	const prefix = "internal/"
	if !strings.HasPrefix(slashPath, prefix) {
		return ""
	}
	rest := strings.TrimPrefix(slashPath, prefix)
	parts := strings.SplitN(rest, "/", 2)
	return parts[0]
}

func validateImportEdge(filePath, srcSlice, impPath string) string {
	if strings.HasPrefix(impPath, "devd/cmd/") {
		return fmt.Sprintf("%s: internal/%s must not import %s", filePath, srcSlice, impPath)
	}
	if !strings.HasPrefix(impPath, "devd/internal/") {
		return ""
	}
	dstSlice := internalSliceName(strings.TrimPrefix(impPath, "devd/"))
	if dstSlice == "" || dstSlice == srcSlice {
		return ""
	}
	if skeletonSlices[srcSlice] && capabilitySlices[dstSlice] {
		return fmt.Sprintf("%s: skeleton package internal/%s must not import capability slice internal/%s", filePath, srcSlice, dstSlice)
	}
	if capabilitySlices[srcSlice] && capabilitySlices[dstSlice] {
		if srcSlice == "jobs" && dstSlice == "runner" {
			return ""
		}
		return fmt.Sprintf("%s: capability slice internal/%s must not import sibling slice internal/%s", filePath, srcSlice, dstSlice)
	}
	return ""
}

func checkFuncMetrics(fset *token.FileSet, fn *ast.FuncDecl) []string {
	var errs []string
	pos := fset.Position(fn.Pos())
	params := countParams(fn.Type.Params)
	if params > maxParams {
		errs = append(errs, fmt.Sprintf("%s:%d func %s has %d params (max %d)", pos.Filename, pos.Line, fn.Name.Name, params, maxParams))
	}
	m := measureBlock(fn.Body.List, 0)
	cyclo := 1 + m.branches
	if cyclo > maxCyclomatic {
		errs = append(errs, fmt.Sprintf("%s:%d func %s cyclomatic complexity %d > %d", pos.Filename, pos.Line, fn.Name.Name, cyclo, maxCyclomatic))
	}
	if m.cognitive > maxCognitive {
		errs = append(errs, fmt.Sprintf("%s:%d func %s cognitive complexity %d > %d", pos.Filename, pos.Line, fn.Name.Name, m.cognitive, maxCognitive))
	}
	if m.maxDepth > maxNesting {
		errs = append(errs, fmt.Sprintf("%s:%d func %s max nesting %d > %d", pos.Filename, pos.Line, fn.Name.Name, m.maxDepth, maxNesting))
	}
	return errs
}

func countParams(fl *ast.FieldList) int {
	if fl == nil {
		return 0
	}
	total := 0
	for _, f := range fl.List {
		if len(f.Names) == 0 {
			total++
		} else {
			total += len(f.Names)
		}
	}
	return total
}

type metrics struct {
	branches  int
	cognitive int
	maxDepth  int
}

func (m *metrics) merge(other metrics) {
	m.branches += other.branches
	m.cognitive += other.cognitive
	if other.maxDepth > m.maxDepth {
		m.maxDepth = other.maxDepth
	}
}

func measureBlock(stmts []ast.Stmt, depth int) metrics {
	res := metrics{maxDepth: depth}
	for _, s := range stmts {
		res.merge(measureStmt(s, depth))
	}
	return res
}

func measureStmt(s ast.Stmt, depth int) metrics {
	switch n := s.(type) {
	case *ast.BlockStmt:
		return measureBlock(n.List, depth)
	case *ast.IfStmt:
		return measureIf(n, depth, false)
	case *ast.ForStmt:
		return nestedBranch(n.Body.List, n.Cond, depth)
	case *ast.RangeStmt:
		return nestedBranch(n.Body.List, nil, depth)
	case *ast.SwitchStmt:
		return measureSwitch(n.Body.List, depth)
	case *ast.TypeSwitchStmt:
		return measureSwitch(n.Body.List, depth)
	case *ast.SelectStmt:
		return measureCommSwitch(n.Body.List, depth)
	default:
		return metrics{maxDepth: depth}
	}
}

func measureIf(n *ast.IfStmt, depth int, isElseIf bool) metrics {
	nextDepth := depth + 1
	cog := 1 + depth
	if isElseIf {
		nextDepth = depth
		cog = 1
	}
	ops := countBoolOps(n.Cond)
	res := metrics{branches: 1 + ops, cognitive: cog + ops, maxDepth: nextDepth}
	res.merge(measureBlock(n.Body.List, nextDepth))
	if n.Else == nil {
		return res
	}
	if elif, ok := n.Else.(*ast.IfStmt); ok {
		res.merge(measureIf(elif, nextDepth, true))
		return res
	}
	if blk, ok := n.Else.(*ast.BlockStmt); ok {
		res.cognitive++
		res.merge(measureBlock(blk.List, nextDepth))
	}
	return res
}

func nestedBranch(body []ast.Stmt, cond ast.Expr, depth int) metrics {
	ops := countBoolOps(cond)
	next := depth + 1
	res := metrics{branches: 1 + ops, cognitive: 1 + depth + ops, maxDepth: next}
	res.merge(measureBlock(body, next))
	return res
}

func measureSwitch(clauses []ast.Stmt, depth int) metrics {
	next := depth + 1
	res := metrics{cognitive: 1 + depth, maxDepth: next}
	for _, c := range clauses {
		cc, ok := c.(*ast.CaseClause)
		if !ok {
			continue
		}
		if len(cc.List) > 0 {
			res.branches++
		}
		res.merge(measureBlock(cc.Body, next))
	}
	return res
}

func measureCommSwitch(clauses []ast.Stmt, depth int) metrics {
	next := depth + 1
	res := metrics{cognitive: 1 + depth, maxDepth: next}
	for _, c := range clauses {
		cc, ok := c.(*ast.CommClause)
		if !ok {
			continue
		}
		if cc.Comm != nil {
			res.branches++
		}
		res.merge(measureBlock(cc.Body, next))
	}
	return res
}

func countBoolOps(expr ast.Expr) int {
	if expr == nil {
		return 0
	}
	count := 0
	ast.Inspect(expr, func(n ast.Node) bool {
		b, ok := n.(*ast.BinaryExpr)
		if ok && (b.Op == token.LAND || b.Op == token.LOR) {
			count++
		}
		return true
	})
	return count
}
