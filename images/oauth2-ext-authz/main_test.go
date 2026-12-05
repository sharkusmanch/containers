package main

import (
	"context"
	core "github.com/envoyproxy/go-control-plane/envoy/config/core/v3"
	auth "github.com/envoyproxy/go-control-plane/envoy/service/auth/v3"
	"net/http"
	"net/http/httptest"
	"net/url"
	"slices"
	"testing"
	"time"
)

func TestCheck(t *testing.T) {
	for _, tc := range []struct {
		name, mode    string
		backend, want int
	}{
		{"refresh", "browser", 202, 0}, {"api", "api", 401, 401}, {"login", "browser", 401, 302}, {"cleared", "browser", 401, 302}, {"cleared-api", "api", 401, 401}, {"group", "browser", 403, 403}, {"unexpected", "browser", 200, 503}, {"redirect", "browser", 302, 503}, {"unavailable", "api", 500, 503},
	} {
		t.Run(tc.name, func(t *testing.T) {
			backend := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Header.Get("Cookie") != "session=a" || r.Header.Get("X-Auth-Request-User") != "" {
					t.Error("unexpected session-check headers")
				}
				w.Header().Add("Set-Cookie", "first=a")
				w.Header().Add("Set-Cookie", "second=b")
				if tc.name == "cleared" || tc.name == "cleared-api" {
					w.Header().Add("Set-Cookie", "session=; Path=/; Max-Age=0")
				}
				w.Header().Set("X-Auth-Request-User", "verified")
				w.Header().Set("Location", "/unexpected")
				w.WriteHeader(tc.backend)
			}))
			defer backend.Close()
			for _, tier := range []string{"ADMIN", "ADULTS"} {
				t.Setenv(tier+"_AUTH_URL", backend.URL)
				t.Setenv(tier+"_SIGN_IN_URL", "https://login.example/start")
			}
			t.Setenv("ALLOWED_HOSTS", "app.example")
			t.Setenv("DEFAULT_TIER", "")
			t.Setenv("DEFAULT_MODE", "")
			s, err := configure()
			if err != nil {
				t.Fatal(err)
			}
			req := &auth.CheckRequest{Attributes: &auth.AttributeContext{ContextExtensions: map[string]string{"tier": "admin", "mode": tc.mode}, Request: &auth.AttributeContext_Request{Http: &auth.AttributeContext_HttpRequest{Host: "app.example", Scheme: "https", Path: "/page?a=x%26y", Headers: map[string]string{"cookie": "session=a", "x-auth-request-email": "unverified", "x-auth-request-user": "unverified"}}}}}
			res, err := s.Check(context.Background(), req)
			if err != nil {
				t.Fatal(err)
			}
			var headers []*core.HeaderValueOption
			if tc.want == 0 {
				ok := res.GetOkResponse()
				if ok == nil || len(ok.Headers) != 1 || ok.Headers[0].GetHeader().Value != "verified" || !slices.Contains(ok.HeadersToRemove, "x-auth-request-email") {
					t.Fatalf("unexpected identity: %v", ok)
				}
				headers = ok.ResponseHeadersToAdd
			} else {
				d := res.GetDeniedResponse()
				if int(d.GetStatus().GetCode()) != tc.want {
					t.Fatalf("unexpected denial %v", d)
				}
				headers = d.Headers
			}
			if tc.want != 503 && (len(headers) < 2 || headers[0].Header.Value != "first=a" || headers[1].Header.Value != "second=b") {
				t.Fatal("missing individual cookies")
			}
			if tc.name == "cleared" || tc.name == "cleared-api" {
				if headers[2].Header.Key != "set-cookie" || headers[2].Header.Value != "session=; Path=/; Max-Age=0" {
					t.Fatal("session deletion missing")
				}
			}
			if tc.want == 302 {
				u, err := url.Parse(headers[len(headers)-1].Header.Value)
				if err != nil || u.Host != "login.example" || u.Query().Get("rd") != "https://app.example/page?a=x%26y" {
					t.Fatal("incorrect login URL")
				}
			}
			req.Attributes.Request.Http.Host = "other.example"
			res, _ = s.Check(context.Background(), req)
			if res.GetDeniedResponse().GetStatus().Code != 403 {
				t.Fatal("unexpected host accepted")
			}
			req.Attributes.Request.Http.Host = "app.example"
			s.client.Timeout = time.Nanosecond
			res, _ = s.Check(context.Background(), req)
			if res.GetDeniedResponse().GetStatus().Code != 503 {
				t.Fatal("timeout did not fail closed")
			}
		})
	}
}

func TestRouteSettings(t *testing.T) {
	for _, tc := range []struct {
		ext         map[string]string
		fixed, want string
	}{
		{nil, "admin", "admin"},
		{map[string]string{"tier": "adults"}, "", "adults"},
		{map[string]string{"tier": "adults"}, "admin", ""},
		{map[string]string{"tier": ""}, "admin", ""},
	} {
		if got := setting(tc.ext, "tier", tc.fixed); got != tc.want {
			t.Errorf("setting(%v, %q) = %q, want %q", tc.ext, tc.fixed, got, tc.want)
		}
	}
}
