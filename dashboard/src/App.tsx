import { useCallback, useState, type FormEvent } from "react";
import { ReviewDetail } from "./Detail";
import { ReviewList, Statistics } from "./Overview";

// sessionStorage: the token is gone when the tab is closed.
const KEY = "reviewloop.token";

function TokenEntry({ refused, onToken }: { refused: boolean; onToken: (token: string) => void }) {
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
        refused && (
          <p role="alert" className="problem">
            The API refused that token.
          </p>
        )
      )}
      <form onSubmit={submit}>
        <label htmlFor="token">API token</label>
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

function Dashboard({ token, onUnauthorized }: { token: string; onUnauthorized: () => void }) {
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

export function App() {
  const [token, setToken] = useState(() => sessionStorage.getItem(KEY));
  const [refused, setRefused] = useState(false);

  const signOut = useCallback(() => {
    sessionStorage.removeItem(KEY);
    setToken(null);
    setRefused(false);
  }, []);
  const onUnauthorized = useCallback(() => {
    signOut();
    setRefused(true);
  }, [signOut]);

  if (token === null) {
    return (
      <TokenEntry
        refused={refused}
        onToken={(entered) => {
          sessionStorage.setItem(KEY, entered);
          setRefused(false);
          setToken(entered);
        }}
      />
    );
  }
  return (
    <>
      <header>
        <h1>ReviewLoop</h1>
        <button onClick={signOut}>Sign out</button>
      </header>
      <Dashboard token={token} onUnauthorized={onUnauthorized} />
    </>
  );
}
