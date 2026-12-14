package dispatch

import (
	"context"
	"encoding/json"
	"errors"
	"math"
	"strings"
	"sync"
	"testing"
	"time"
)

func fixture() (Config, Input) {
	k := Key{ID: "k", Secret: "local-secret", Enabled: true}
	a := Account{UID: "a", Realm: "cn", Enabled: true, URL: "http://127.0.0.1:1/chat", Headers: map[string]string{"Authorization": "fixture"}}
	b := a
	b.UID = "b"
	return Config{Keys: []Key{k}, Accounts: []Account{a, b}}, Input{Secret: k.Secret, Realm: "cn", Model: "Demo/One"}
}

type reader func(string) (int64, float64, error)

func acquire(t *testing.T, p *Pool, c Config, in Input, quota reader, want int) *Lease {
	t.Helper()
	l, status, err := p.Acquire(context.Background(), c, in, quota)
	if status != want || (l != nil) != (want == 200) || (err == nil) != (want == 200) {
		t.Fatalf("status=%d error=%v lease=%v, want %d", status, err, l != nil, want)
	}
	if err != nil && strings.Contains(err.Error(), "local-secret") {
		t.Fatal("leaked credential")
	}
	return l
}

func TestPolicy(t *testing.T) {
	for _, tc := range []struct {
		name   string
		change func(*Config, *Input)
		code   int
	}{
		{"no keys", func(c *Config, i *Input) { c.Keys = nil }, 401},
		{"anonymous", func(c *Config, i *Input) { i.Secret = " " }, 401},
		{"case sensitive", func(c *Config, i *Input) { i.Secret = strings.ToUpper(i.Secret) }, 401},
		{"disabled", func(c *Config, i *Input) { c.Keys[0].Enabled = false }, 401},
		{"ambiguous secret", func(c *Config, i *Input) { k := c.Keys[0]; k.ID = "second"; c.Keys = append(c.Keys, k) }, 401},
		{"ambiguous id", func(c *Config, i *Input) { k := c.Keys[0]; k.Secret = "other"; c.Keys = append(c.Keys, k) }, 401},
		{"missing id", func(c *Config, i *Input) { c.Keys[0].ID = "" }, 401},
		{"restricted model", func(c *Config, i *Input) { c.Keys[0].Models = []string{"other*"} }, 403},
		{"missing model restricted", func(c *Config, i *Input) { c.Keys[0].Models = []string{"*"}; i.Model = "" }, 403},
		{"account exact", func(c *Config, i *Input) { c.Keys[0].Accounts = []string{"*"} }, 503},
		{"unknown realm", func(c *Config, i *Input) { i.Realm = "intl" }, 503},
		{"expired or disabled", func(c *Config, i *Input) { c.Accounts[0].Expires = time.Now().Unix(); c.Accounts[1].Enabled = false }, 503},
		{"malformed target", func(c *Config, i *Input) { c.Accounts[0].URL = "file:/bad"; c.Accounts[1].Proxy = "bad" }, 503},
		{"account models", func(c *Config, i *Input) { c.Accounts[0].Models = []string{"only"}; i.Exclude = []string{"b"} }, 503},
		{"duplicate account", func(c *Config, i *Input) { c.Accounts[1].UID = "a" }, 503},
		{"exclusion", func(c *Config, i *Input) { i.Exclude = []string{"a", "b"} }, 503},
		{"negative limit", func(c *Config, i *Input) { c.Limit = -1 }, 503},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := New()
			c, in := fixture()
			tc.change(&c, &in)
			acquire(t, p, c, in, func(string) (int64, float64, error) { t.Fatal("unexpected quota read"); return 0, 0, nil }, tc.code)
			if p.total != 0 {
				t.Fatal("denial held permits")
			}
		})
	}
}

func TestSnapshotAndGlob(t *testing.T) {
	var c Config
	err := json.Unmarshal([]byte(`{"keys":[{"id":"k","secret":"fixture","enabled":true,"realm":"cn","models":["D*O/O[!x]?"],"accounts":["a"],"daily_tokens":23,"daily_credit":0.4}],"accounts":[{"uid":"a","realm":"cn","enabled":true,"models":["*one"],"headers":{"x":"original"},"url":"https://local.invalid","proxy":"socks5h://127.0.0.1:1"}],"wait_ms":10,"account_limit":1}`), &c)
	if err != nil || c.WaitMS != 10 || c.AccountLimit != 1 || c.Keys[0].DailyTokens != 23 || c.Keys[0].DailyCredit != 0.4 {
		t.Fatal("wrong JSON contract")
	}
	p := New()
	in := Input{Secret: "fixture", Model: "demo/ONE"}
	l := acquire(t, p, c, in, func(string) (int64, float64, error) { return 22, .39, nil }, 200)
	l.Account.Headers["x"] = "mutated"
	l.Account.Models[0] = "other"
	l.Key.Accounts[0] = "b"
	l.Key.ID = "mutated"
	l.Account.UID = "mutated"
	l.Release(200)
	if c.Accounts[0].Headers["x"] != "original" || len(p.accounts)+len(p.keys) != 0 {
		t.Fatal("mutation escaped snapshot")
	}
	acquire(t, p, c, in, func(string) (int64, float64, error) { return 22, .3, nil }, 200).Release(200)
}

func TestQuotaFailClosed(t *testing.T) {
	c, in := fixture()
	c.Limit = 1
	c.Keys[0].DailyTokens = 10
	c.Keys[0].DailyCredit = .3
	p := New()
	acquire(t, p, c, in, nil, 503)
	for _, tc := range []struct {
		tokens int64
		credit float64
		err    error
		code   int
	}{
		{9, .29, nil, 200}, {10, 0, nil, 403}, {0, .3, nil, 403}, {0, .29999999999, nil, 403},
		{-1, 0, nil, 503}, {0, -1, nil, 503}, {0, math.NaN(), nil, 503}, {0, math.Inf(1), nil, 503},
		{0, 0, errors.New("local-secret"), 503},
	} {
		l := acquire(t, p, c, in, func(id string) (int64, float64, error) {
			if id != "k" {
				t.Fatal("wrong quota owner")
			}
			return tc.tokens, tc.credit, tc.err
		}, tc.code)
		l.Release(200)
		if p.total != 0 || len(p.keys)+len(p.accounts) != 0 {
			t.Fatal("quota leak")
		}
	}
}

func TestStickyRetryCooldown(t *testing.T) {
	c, in := fixture()
	p := New()
	now := time.Unix(10000, 0)
	p.now = func() time.Time { return now }
	pick := func(want string, status int) {
		t.Helper()
		l := acquire(t, p, c, in, nil, 200)
		if l.Account.UID != want {
			t.Fatalf("got %s want %s", l.Account.UID, want)
		}
		l.Release(status)
	}
	pick("a", 200)
	pick("b", 200)
	c.Accounts[1].Priority = 10
	in.Session = "turn"
	pick("b", 200)
	c.Accounts[0].Priority = 20
	pick("b", 429)
	in.Exclude = []string{"b"}
	pick("a", 200)
	in.Exclude = nil
	pick("a", 503)
	acquire(t, p, c, in, nil, 429)
	in.Model = "other"
	pick("b", 200)
	in.Model = "demo/one"
	now = now.Add(4 * time.Second)
	pick("a", 200)
	now = now.Add(time.Minute)
	c.Keys[0].Accounts = []string{"b"}
	pick("b", 200)
	c.Keys[0].Accounts = nil
	now = now.Add(3 * time.Hour)
	pick("a", 401)
	in.Model = "other"
	pick("b", 200)
	if Retryable(200) || Retryable(401) || Retryable(499) || Retryable(0) || !Retryable(429) || !Retryable(503) {
		t.Fatal("retry policy")
	}
}

func TestConcurrentReleaseAndLimits(t *testing.T) {
	for _, kind := range []string{"global", "key", "account"} {
		t.Run(kind, func(t *testing.T) {
			c, in := fixture()
			p := New()
			first := acquire(t, p, c, in, nil, 200)
			switch kind {
			case "global":
				c.Limit = 1
			case "key":
				c.Keys[0].Limit = 1
			case "account":
				c.AccountLimit = 1
				second := acquire(t, p, c, in, nil, 200)
				if second.Account.UID == first.Account.UID {
					t.Fatal("busy account reused")
				}
				second.Release(200)
				c.Keys[0].Accounts = []string{first.Account.UID}
			}
			acquire(t, p, c, in, nil, 429)
			copied := *first
			var wg sync.WaitGroup
			wg.Add(1)
			go func() { defer wg.Done(); copied.Release(200) }()
			first.Release(200)
			wg.Wait()
			current := acquire(t, p, c, in, nil, 200)
			first.Release(429)
			acquire(t, p, c, in, nil, 429)
			current.Release(200)
			if p.total != 0 || len(p.cooldown) > 0 {
				t.Fatal("duplicate release altered state")
			}
		})
	}
}

func TestWaitingQuotaAndCancellation(t *testing.T) {
	for _, mode := range []string{"cancel", "timeout", "quota", "acquire", "expire"} {
		t.Run(mode, func(t *testing.T) {
			c, in := fixture()
			p := New()
			now := time.Unix(10000, 0)
			p.now = func() time.Time { return now }
			c.Limit = 1
			c.Accounts = c.Accounts[:1]
			c.Accounts[0].Expires = now.Unix() + 1
			held := acquire(t, p, c, in, nil, 200)
			defer held.Release(200)
			c.WaitMS = 1500
			if mode == "timeout" {
				c.WaitMS = 40
			}
			c.Keys[0].DailyTokens = 1
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			queued := make(chan struct{})
			result := make(chan int, 1)
			go func() {
				calls := 0
				lease, status, err := p.Acquire(ctx, c, in, func(string) (int64, float64, error) {
					calls++
					if calls == 1 {
						close(queued)
					} else if mode == "quota" {
						return 1, 0, nil
					}
					return 0, 0, nil
				})
				if status == 499 && !errors.Is(err, context.Canceled) {
					t.Error("missing cancellation")
				}
				if status == 200 && calls != 2 {
					t.Error("missed quota recheck")
				}
				lease.Release(200)
				result <- status
			}()
			select {
			case <-queued:
			case <-time.After(time.Second):
				t.Fatal("not queued")
			}
			want := 200
			switch mode {
			case "cancel":
				want = 499
				cancel()
			case "timeout":
				want = 429
			default:
				if mode == "quota" {
					want = 403
				}
				if mode == "expire" {
					now = now.Add(time.Second)
					want = 503
				}
				held.Release(200)
			}
			select {
			case got := <-result:
				if got != want {
					t.Fatalf("got %d want %d", got, want)
				}
			case <-time.After(time.Second):
				t.Fatal("did not wake")
			}
			held.Release(200)
			if p.total != 0 {
				t.Fatal("permit leaked")
			}
		})
	}
}

func TestQuotaDoesNotLockOtherKeys(t *testing.T) {
	c, in := fixture()
	p := New()
	c.Keys[0].DailyTokens = 5
	c.Keys = append(c.Keys, Key{ID: "k2", Secret: "second", Enabled: true})
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	entered, unblock := make(chan struct{}), make(chan struct{})
	result := make(chan int, 1)
	go func() {
		l, status, _ := p.Acquire(ctx, c, in, func(string) (int64, float64, error) {
			close(entered)
			<-unblock
			return 0, 0, nil
		})
		l.Release(200)
		result <- status
	}()
	<-entered
	other := in
	other.Secret = "second"
	done := make(chan int, 1)
	go func() {
		l, status, _ := p.Acquire(context.Background(), c, other, nil)
		l.Release(200)
		done <- status
	}()
	select {
	case status := <-done:
		if status != 200 {
			t.Error("other key denied")
		}
	case <-time.After(time.Second):
		t.Error("quota reader held pool mutex")
	}
	cancel()
	close(unblock)
	if <-result != 499 {
		t.Fatal("cancel ignored during quota read")
	}
}

func TestSessionIsolationAndHistory(t *testing.T) {
	p := New()
	c, in := fixture()
	in.Session = "same-session"
	c.Keys = append(c.Keys, Key{ID: "other", Secret: "second", Enabled: true})
	pick := func(want string) {
		t.Helper()
		l := acquire(t, p, c, in, nil, 200)
		if l.Account.UID != want {
			t.Fatalf("got %s want %s", l.Account.UID, want)
		}
		l.Release(200)
	}
	pick("a")
	pick("a")
	in.Secret = "second"
	pick("b")
	in.Secret = c.Keys[0].Secret
	pick("a")
	in.Exclude = []string{"a"}
	pick("b")
	in.Exclude = []string{"b"}
	c.Accounts = append(c.Accounts, Account{UID: "cold", Priority: 100, Enabled: true, Realm: "cn", URL: c.Accounts[0].URL})
	pick("a")
	c.Keys[0].Accounts = []string{"cold"}
	pick("cold")
}

func TestBoundRealmWinsOverDefaultAndNeverFallsBack(t *testing.T) {
	c, in := fixture()
	p := New()
	c.Keys[0].Realm = "intl"
	c.Accounts[1].Realm = "intl"
	c.Accounts[0].Priority = 100
	l := acquire(t, p, c, in, nil, 200)
	if l.Account.Realm != "intl" {
		t.Fatal("default overrode key binding")
	}
	l.Release(200)
	in.Exclude = []string{l.Account.UID}
	acquire(t, p, c, in, nil, 503)
}

func TestQuotaReadRollback(t *testing.T) {
	c, in := fixture()
	c.Accounts = c.Accounts[:1]
	p := New()
	previous := acquire(t, p, c, in, nil, 200)
	c.Keys[0].DailyTokens = 10
	acquire(t, p, c, in, func(string) (int64, float64, error) {
		previous.Release(429)
		return 0, 0, nil
	}, 429)
	if p.total != 0 {
		t.Fatal("cooldown changed during quota read")
	}
	in.Model = "other"
	func() {
		defer func() {
			if recover() == nil {
				t.Fatal("missing reader panic")
			}
		}()
		p.Acquire(context.Background(), c, in, func(string) (int64, float64, error) { panic("fixture") })
	}()
	if p.total != 0 || len(p.keys) != 0 || len(p.accounts) != 0 {
		t.Fatal("reader panic leaked reservations")
	}
}

func TestQuotaResetAndDynamicPolicy(t *testing.T) {
	c, in := fixture()
	p := New()
	used := int64(50)
	quota := func(string) (int64, float64, error) { return used, 0, nil }
	c.Keys[0].DailyTokens = 50
	acquire(t, p, c, in, quota, 403)
	// Ledger callback owns the local calendar; no sticky denial across midnight.
	used = 0
	l := acquire(t, p, c, in, quota, 200)
	c.Keys[0].Enabled = false
	acquire(t, p, c, in, quota, 401)
	c.Keys[0].Enabled = true
	c.Keys[0].Limit = 1
	acquire(t, p, c, in, quota, 429)
	l.Release(200)
	acquire(t, p, c, in, quota, 200).Release(200)
}

func TestWeightedPriorityAndFallback(t *testing.T) {
	c, in := fixture()
	p := New()
	c.Accounts[0].Weight = 4
	c.Accounts[1].Weight = 2
	c.Accounts = append(c.Accounts, Account{UID: "default", Enabled: true, Realm: "cn", URL: c.Accounts[0].URL})
	for _, want := range []string{"a", "b", "a"} {
		l := acquire(t, p, c, in, nil, 200)
		if l.Account.UID != want {
			t.Fatalf("expected %s, got %s", want, l.Account.UID)
		}
		l.Release(200)
	}
	in.Exclude = []string{"a", "b"}
	l := acquire(t, p, c, in, nil, 200)
	if l.Account.UID != "default" {
		t.Fatal("default account unavailable")
	}
	l.Release(200)
}
