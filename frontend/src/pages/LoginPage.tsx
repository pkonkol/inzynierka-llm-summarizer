import type { FormEvent } from "react";
import { useEffect, useState } from "react";

import { errorText, login, setToken } from "../api/client";
import { Alert } from "../components/ui/Alert";
import { Button } from "../components/ui/Button";
import { FieldLabel, Input } from "../components/ui/Field";
import { Panel } from "../components/ui/Panel";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { useIsLoggedIn } from "../hooks/useIsLoggedIn";
import { navigateTo, redirectTo, returnPathAfterLogin } from "../utils/routing";

export function LoginPage() {
  useDocumentTitle("Logowanie");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState(false);
  const isLoggedIn = useIsLoggedIn();
  // Read once: logging in changes the address before the effect below runs.
  const [returnPath] = useState(returnPathAfterLogin);

  useEffect(() => {
    if (isLoggedIn) redirectTo(returnPath);
  }, [isLoggedIn, returnPath]);

  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault();
    setIsLoading(true);
    setError(null);

    try {
      const { token } = await login(password);
      setToken(token);
      navigateTo(returnPath);
    } catch (loginError) {
      setError(`Nie udało się zalogować: ${errorText(loginError)}`);
      setIsLoading(false);
    }
  };

  // The redirect above is already on its way; rendering the form would flash it at someone
  // who is signed in.
  if (isLoggedIn) return null;

  return (
    <main className="mx-auto grid min-h-screen w-full max-w-sm content-center px-4 py-8">
      <Panel padding="xl">
        <form className="grid gap-4" onSubmit={handleSubmit}>
          <h1>Dostęp wymagany</h1>
          <div className="grid gap-2">
            <FieldLabel htmlFor="login-password">Hasło</FieldLabel>
            <Input
              id="login-password"
              autoFocus
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              disabled={isLoading}
            />
          </div>
          {error ? <Alert tone="danger">{error}</Alert> : null}
          <Button type="submit" variant="primary" disabled={isLoading || !password}>
            {isLoading ? "..." : "Wejdź"}
          </Button>
        </form>
      </Panel>
    </main>
  );
}
