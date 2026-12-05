package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	core "github.com/envoyproxy/go-control-plane/envoy/config/core/v3"
	auth "github.com/envoyproxy/go-control-plane/envoy/service/auth/v3"
	typ "github.com/envoyproxy/go-control-plane/envoy/type/v3"
	statuspb "google.golang.org/genproto/googleapis/rpc/status"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/health"
	healthpb "google.golang.org/grpc/health/grpc_health_v1"
)

type backend struct {
	check  string
	signin *url.URL
}
type server struct {
	auth.UnimplementedAuthorizationServer
	tiers                    map[string]backend
	hosts                    map[string]bool
	defaultTier, defaultMode string
	client                   *http.Client
}

func configure() (*server, error) {
	s := &server{tiers: map[string]backend{}, hosts: map[string]bool{}, defaultTier: os.Getenv("DEFAULT_TIER"), defaultMode: os.Getenv("DEFAULT_MODE"), client: &http.Client{Timeout: 2 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}}
	for _, t := range []string{"admin", "adults"} {
		key := strings.ToUpper(t)
		check, err := url.Parse(os.Getenv(key + "_AUTH_URL"))
		if err != nil || check.Hostname() == "" || check.User != nil || (check.Scheme != "https" && check.Scheme != "http") {
			return nil, fmt.Errorf("invalid %s_AUTH_URL", key)
		}
		signin, err := url.Parse(os.Getenv(key + "_SIGN_IN_URL"))
		if err != nil || signin.Hostname() == "" || signin.User != nil || signin.Scheme != "https" || signin.Fragment != "" {
			return nil, fmt.Errorf("invalid %s_SIGN_IN_URL", key)
		}
		s.tiers[t] = backend{check.String(), signin}
	}
	for _, h := range strings.Split(os.Getenv("ALLOWED_HOSTS"), ",") {
		h = strings.ToLower(strings.TrimSpace(h))
		u, err := url.Parse("https://" + h)
		if err != nil || h == "" || u.Host != h || strings.ContainsAny(h, "*\\%") || u.User != nil || u.Hostname() == "" {
			return nil, errors.New("invalid ALLOWED_HOSTS")
		}
		s.hosts[h] = true
	}
	return s, nil
}
func header(k, v string, action core.HeaderValueOption_HeaderAppendAction) *core.HeaderValueOption {
	return &core.HeaderValueOption{Header: &core.HeaderValue{Key: k, Value: v}, AppendAction: action}
}
func deny(code int, headers []*core.HeaderValueOption) *auth.CheckResponse {
	return &auth.CheckResponse{Status: &statuspb.Status{Code: int32(codes.PermissionDenied)}, HttpResponse: &auth.CheckResponse_DeniedResponse{DeniedResponse: &auth.DeniedHttpResponse{Status: &typ.HttpStatus{Code: typ.StatusCode(code)}, Headers: headers}}}
}
func setting(ext map[string]string, key, fixed string) string {
	if value, ok := ext[key]; ok {
		if fixed != "" && value != fixed {
			return ""
		}
		return value
	}
	return fixed
}
func (s *server) Check(ctx context.Context, in *auth.CheckRequest) (*auth.CheckResponse, error) {
	attrs := in.GetAttributes()
	h := attrs.GetRequest().GetHttp()
	ext := attrs.GetContextExtensions()
	b, ok := s.tiers[setting(ext, "tier", s.defaultTier)]
	mode := setting(ext, "mode", s.defaultMode)
	if !ok || (mode != "browser" && mode != "api") {
		return deny(403, nil), nil
	}
	host := strings.ToLower(h.GetHost())
	path := h.GetPath()
	if h.GetScheme() != "https" || !s.hosts[host] || !strings.HasPrefix(path, "/") || strings.ContainsAny(path, "\\#\r\n") {
		return deny(403, nil), nil
	}
	if _, err := url.ParseRequestURI(path); err != nil {
		return deny(403, nil), nil
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, b.check, nil)
	if err != nil {
		return deny(503, nil), nil
	}
	identities := []string{"x-auth-request-user", "x-auth-request-email"}
	remove := map[string]bool{}
	for _, k := range identities {
		remove[k] = true
	}
	take := func(k, v string) {
		k = strings.ToLower(k)
		switch k {
		case "cookie":
			req.Header.Add("Cookie", v)
		case "authorization":
			req.Header.Add("Authorization", v)
		}
		if strings.HasPrefix(k, "x-auth-request-") {
			remove[k] = true
		}
	}
	if raw := h.GetHeaderMap(); raw != nil {
		for _, v := range raw.GetHeaders() {
			take(v.GetKey(), string(v.GetRawValue()))
		}
	} else {
		for k, v := range h.GetHeaders() {
			take(k, v)
		}
	}
	res, err := s.client.Do(req)
	if err != nil {
		return deny(503, nil), nil
	}
	defer res.Body.Close()
	var cookies []*core.HeaderValueOption
	for _, v := range res.Header.Values("Set-Cookie") {
		cookies = append(cookies, header("set-cookie", v, core.HeaderValueOption_APPEND_IF_EXISTS_OR_ADD))
	}
	switch res.StatusCode {
	case 202:
		ok := &auth.OkHttpResponse{ResponseHeadersToAdd: cookies}
		for _, k := range identities {
			if vals := res.Header.Values(k); len(vals) == 1 && vals[0] != "" {
				ok.Headers = append(ok.Headers, header(k, vals[0], core.HeaderValueOption_OVERWRITE_IF_EXISTS_OR_ADD))
				delete(remove, k)
			}
		}
		for k := range remove {
			ok.HeadersToRemove = append(ok.HeadersToRemove, k)
		}
		return &auth.CheckResponse{Status: &statuspb.Status{Code: int32(codes.OK)}, HttpResponse: &auth.CheckResponse_OkResponse{OkResponse: ok}}, nil
	case 401:
		// OAuth2 Proxy clears a denied provider session and returns 401. Avoid
		// redirecting the browser into a sign-in loop for that session.
		for _, cookie := range res.Cookies() {
			if cookie.MaxAge < 0 || (!cookie.Expires.IsZero() && cookie.Expires.Before(time.Now())) {
				return deny(403, cookies), nil
			}
		}
		if mode == "api" {
			return deny(401, cookies), nil
		}
		signin := *b.signin
		q := signin.Query()
		q.Set("rd", "https://"+host+path)
		signin.RawQuery = q.Encode()
		return deny(302, append(cookies, header("location", signin.String(), core.HeaderValueOption_OVERWRITE_IF_EXISTS_OR_ADD))), nil
	case 403:
		return deny(403, cookies), nil
	default:
		return deny(503, nil), nil
	}
}
func main() {
	s, err := configure()
	if err != nil {
		log.Fatal(err)
	}
	listener, err := net.Listen("tcp", ":9000")
	if err != nil {
		log.Fatal(err)
	}
	g := grpc.NewServer()
	auth.RegisterAuthorizationServer(g, s)
	hs := health.NewServer()
	healthpb.RegisterHealthServer(g, hs)
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	go func() { <-ctx.Done(); hs.Shutdown(); g.GracefulStop() }()
	if err := g.Serve(listener); err != nil {
		log.Fatal(err)
	}
}
