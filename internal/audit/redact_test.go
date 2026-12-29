package audit

import (
	"strings"
	"testing"
)

func TestRedactTextEmptyAndWhitespace(t *testing.T) {
	cases := []struct {
		name string
		in   string
		want string
	}{
		{name: "empty", in: "", want: ""},
		{name: "spaces_only", in: "   ", want: "   "},
		{name: "mixed_ascii_whitespace", in: " \t\r\n\v\f", want: " \t\r\n\v\f"},
		{name: "preserves_internal_whitespace", in: "Bearer\t  tok123\n--token\r\nval456\v\fok", want: "Bearer\t  [REDACTED]\n--token\r\n[REDACTED]\v\fok"},
		{name: "noop_plain_command", in: "ls -la /tmp/project/file.go", want: "ls -la /tmp/project/file.go"},
		{name: "noop_url_without_secret", in: "curl -s https://example.com:8443/api/v1/health", want: "curl -s https://example.com:8443/api/v1/health"},
		{name: "noop_trailing_colon_empty_value", in: "Authorization: token= password=\"\" secret=, key:", want: "Authorization: token= password=\"\" secret=, key:"},
		{name: "noop_leading_separator", in: "=value :value", want: "=value :value"},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := RedactText(tc.in); got != tc.want {
				t.Fatalf("RedactText(%q) = %q, want %q", tc.in, got, tc.want)
			}
		})
	}
}

func TestRedactTextHeadersAndBearer(t *testing.T) {
	cases := []struct {
		name string
		in   string
		want string
	}{
		{name: "authorization_bearer", in: "Authorization: Bearer abc.def.ghi", want: "Authorization: Bearer [REDACTED]"},
		{name: "lowercase_bearer", in: "authorization: bearer my-secret-token", want: "authorization: bearer [REDACTED]"},
		{name: "quoted_bearer_value", in: `bearer "wrapped-token",`, want: `bearer "[REDACTED]",`},
		{name: "bearer_followed_by_flag", in: "Bearer --verbose", want: "Bearer --verbose"},
		{name: "header_kv_no_space", in: "X-Auth-Token:supersecret", want: "X-Auth-Token:[REDACTED]"},
		{name: "cookie_header_kv", in: "Cookie:sessionid123", want: "Cookie:[REDACTED]"},
		{name: "cookie_header_with_eq_not_split_on_colon", in: "Cookie:session=abc123", want: "Cookie:session=abc123"},
		{name: "api_key_header_kv", in: "X-API-Key:myvalue123;", want: "X-API-Key:[REDACTED];"},
		{name: "bearer_token_chaining_flag", in: "Bearer --api-key nextval done", want: "Bearer --api-key [REDACTED] done"},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := RedactText(tc.in); got != tc.want {
				t.Fatalf("RedactText(%q) = %q, want %q", tc.in, got, tc.want)
			}
		})
	}
}

func TestRedactTextFlagsAndPrivateEdgeCases(t *testing.T) {
	cases := []struct {
		name string
		in   string
		want string
	}{
		{name: "sensitive_flag_with_value", in: "--token s3cr3t --other ok", want: "--token [REDACTED] --other ok"},
		{name: "sensitive_flag_eq_form", in: "--api-key=abc123", want: "--api-key=[REDACTED]"},
		{name: "sensitive_flag_colon_form", in: "--client-secret:abc123", want: "--client-secret:[REDACTED]"},
		{name: "sensitive_flag_followed_by_flag", in: "--password --dry-run", want: "--password --dry-run"},
		{name: "single_dash_not_expecting_next", in: "-token nextword", want: "-token nextword"},
		{name: "private_boolean_flag_noop", in: "gh repo create myrepo --private demo", want: "gh repo create myrepo --private demo"},
		{name: "private_boolean_flag_mixed_case", in: "tool --PRIVATE keepme", want: "tool --PRIVATE keepme"},
		{name: "private_compound_flag_redacts_next", in: "tool --private-key pemdata", want: "tool --private-key [REDACTED]"},
		{name: "private_kv_redacts_value", in: "private=true", want: "private=[REDACTED]"},
		{name: "private_key_kv_redacts_value", in: "private_key=mykey", want: "private_key=[REDACTED]"},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := RedactText(tc.in); got != tc.want {
				t.Fatalf("RedactText(%q) = %q, want %q", tc.in, got, tc.want)
			}
		})
	}
}

func TestRedactTextNestedPayloadAndKeySegments(t *testing.T) {
	cases := []struct {
		name string
		in   string
		want string
	}{
		{name: "json_nested_field_with_quotes", in: `{"auth.token":"secretVal",`, want: `{"auth.token":"[REDACTED]",`},
		{name: "json_camel_case_secret", in: `{"clientSecret":"xyz789"};`, want: `{"clientSecret":"[REDACTED]"};`},
		{name: "slash_delimited_key", in: `env/db/password=hunter2`, want: `env/db/password=[REDACTED]`},
		{name: "dot_delimited_credential", in: `service.credential="cred-val"`, want: `service.credential="[REDACTED]"`},
		{name: "parenthesized_kv", in: `(apiKey=my-key)`, want: `(apiKey=[REDACTED])`},
		{name: "bracketed_kv_list", in: `[passwd=abc], [pwd=def];`, want: `[passwd=[REDACTED]], [pwd=[REDACTED]];`},
		{name: "single_token_multiple_kv_collapses_after_first_eq", in: `[passwd=abc],[pwd=def];`, want: `[passwd=[REDACTED]];`},
		{name: "cred_segment", in: `aws_cred=12345`, want: `aws_cred=[REDACTED]`},
		{name: "eq_precedes_colon", in: `user.key=http://host:8080`, want: `user.key=[REDACTED]`},
		{name: "non_sensitive_key_with_secret_value", in: `note="sk-1234567890123456"`, want: `note="[REDACTED]"`},
		{name: "non_sensitive_nested_key_noop", in: `{"service.host":"example.com",`, want: `{"service.host":"example.com",`},
		{name: "non_sensitive_value_with_colon_noop", in: `image:alpine:3.19`, want: `image:alpine:3.19`},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := RedactText(tc.in); got != tc.want {
				t.Fatalf("RedactText(%q) = %q, want %q", tc.in, got, tc.want)
			}
		})
	}
}

func TestRedactTextKnownSecretPrefixesAndMinLengths(t *testing.T) {
	for _, rule := range knownSecretPrefixes {
		t.Run(rule.prefix, func(t *testing.T) {
			exact := rule.prefix + strings.Repeat("a", rule.minLen-len(rule.prefix))
			if len(exact) != rule.minLen {
				t.Fatalf("setup error: len(%q) = %d, want %d", exact, len(exact), rule.minLen)
			}
			if got := RedactText(exact); got != redactedMarker {
				t.Fatalf("RedactText(%q) [len=%d] = %q, want %q", exact, len(exact), got, redactedMarker)
			}

			wrapped := `("` + exact + `"),`
			wantWrapped := `("` + redactedMarker + `"),`
			if got := RedactText(wrapped); got != wantWrapped {
				t.Fatalf("RedactText(%q) = %q, want %q", wrapped, got, wantWrapped)
			}

			if rule.minLen > len(rule.prefix) {
				tooShort := exact[:rule.minLen-1]
				if got := RedactText(tooShort); got != tooShort {
					t.Fatalf("RedactText(%q) [len=%d] = %q, want unchanged", tooShort, len(tooShort), got)
				}
			}
		})
	}
}

func TestRedactTextJWTDetection(t *testing.T) {
	validJWT := "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NSJ9.signaturepart"
	shortJWT := "eyJhbGciOi.eyJzdWIi.sig" // len < 30
	oneDot := "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0"
	threeDots := "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NSJ9.sig.extra"
	wrongPrefix := "abcJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NSJ9.signaturepart"

	cases := []struct {
		name string
		in   string
		want string
	}{
		{name: "valid_jwt", in: validJWT, want: redactedMarker},
		{name: "wrapped_jwt", in: `["` + validJWT + `"];`, want: `["` + redactedMarker + `"];`},
		{name: "too_short_jwt", in: shortJWT, want: shortJWT},
		{name: "one_dot_not_jwt", in: oneDot, want: oneDot},
		{name: "three_dots_not_jwt", in: threeDots, want: threeDots},
		{name: "wrong_prefix_not_jwt", in: wrongPrefix, want: wrongPrefix},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := RedactText(tc.in); got != tc.want {
				t.Fatalf("RedactText(%q) = %q, want %q", tc.in, got, tc.want)
			}
		})
	}
}
