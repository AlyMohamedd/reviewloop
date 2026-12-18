import { useCallback, useEffect, useState, type FormEvent } from "react";
import { endSession, whoAmI } from "./api";
import { ReviewDetail } from "./Detail";
import { ReviewList, Statistics } from "./Overview";

// sessionStorage: the token is gone when the tab is closed.
const KEY = "reviewloop.token";

type Notice = "token" | "session" | null;

function TokenEntry({ notice, onToken }: { notice: Notice; onToken: (token: string) => void }) {
  const [value, setValue] = useState("");
  const [invalid, setInvalid] = useState(false);

  function submit(event: FormEvent) {
    event.preventDefault();
    const token = value.trim();
    if (token === "") return;
    // Anything else cannot be sent in a header as it is.
    if (!/^[\x20-\x7e]+$/.test(token)) return setInvalid(true);
    onToken(token);
  }

  return (
    <main className="entry">
      <h1>ReviewLoop</h1>
      {invalid ? (
        <p role="alert" className="problem">
          The token has characters that cannot be sent. Use plain letters, digits and symbols.
        </p>
      ) : (
        notice !== null && (
          <p role="alert" className="problem">
            {notice === "token" ? "The API refused that token." : "Your sign-in has ended."}
          </p>
        )
      )}
      <p>
        <a className="button" href="/auth/login">
          Sign in with GitHub
        </a>
      </p>
      <p className="quiet">Only GitHub accounts on the allowed list can sign in.</p>
      <form onSubmit={submit}>
        <label htmlFor="token">Or use the API token</label>
        <input
          id="token"
          type="password"
          autoComplete="off"
          autoFocus
          value={value}
          onChange={(event) => setValue(event.target.value)}
        />
        <button type="submit">Sign in</button>
      </form>
      <p className="quiet">
        The value of DASHBOARD_TOKEN in .env. It is kept in this tab until you sign out or close it.
      </p>
    </main>
  );
}

function Dashboard({
  token,
  onUnauthorized,
}: {
  token: string | null;
  onUnauthorized: () => void;
}) {
  const [open, setOpen] = useState<number | null>(null);
  const [pages, setPages] = useState<number[]>([]);
  const session = { token, onUnauthorized };
  return (
    <main>
      {open === null ? (
        <>
          <Statistics {...session} />
          <ReviewList {...session} pages={pages} onPages={setPages} onOpen={setOpen} />
        </>
      ) : (
        <>
          <p>
            <button onClick={() => setOpen(null)}>Back to the list</button>
          </p>
          <ReviewDetail {...session} id={open} />
        </>
      )}
    </main>
  );
}

/** How this tab is signed in: with a token kept in sessionStorage, or by the session cookie. */
type Auth =
  | { kind: "checking" }
  | { kind: "out"; notice: Notice }
  | { kind: "token"; token: string }
  | { kind: "session"; login: string };

export function App() {
  const [auth, setAuth] = useState<Auth>(() => {
    const token = sessionStorage.getItem(KEY);
    return token === null ? { kind: "checking" } : { kind: "token", token };
  });

  // No token: ask whether the session cookie is good.
  useEffect(() => {
    if (auth.kind !== "checking") return;
    let current = true;
    void whoAmI().then((login) => {
      if (current) setAuth(login === null ? { kind: "out", notice: null } : { kind: "session", login });
    });
    return () => {
      current = false;
    };
  }, [auth.kind]);

  const kind = auth.kind;
  const signOut = useCallback(() => {
    sessionStorage.removeItem(KEY);
    if (kind === "session") void endSession();
    setAuth({ kind: "out", notice: null });
  }, [kind]);
  const onUnauthorized = useCallback(() => {
    sessionStorage.removeItem(KEY);
    setAuth({ kind: "out", notice: kind === "session" ? "session" : "token" });
  }, [kind]);

  if (auth.kind === "checking") {
    return (
      <main className="entry">
        <h1>ReviewLoop</h1>
        <p role="status">Checking sign-in…</p>
      </main>
    );
  }
  if (auth.kind === "out") {
    return (
      <TokenEntry
        notice={auth.notice}
        onToken={(entered) => {
          sessionStorage.setItem(KEY, entered);
          setAuth({ kind: "token", token: entered });
        }}
      />
    );
  }
  return (
    <>
      <header>
        <h1>ReviewLoop</h1>
        <span className="quiet">
          {auth.kind === "session" ? `Signed in as ${auth.login}` : "Signed in with a token"}
        </span>
        <button onClick={signOut}>Sign out</button>
      </header>
      <Dashboard token={auth.kind === "token" ? auth.token : null} onUnauthorized={onUnauthorized} />
    </>
  );
}
