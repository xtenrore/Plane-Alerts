import { useAuth } from "@/lib/auth";

/** Shown while a page is on its way. Says so when the server does not answer. */
export function Wait() {
  const { trouble } = useAuth();
  return <div className="page-wait" role="status">{trouble ? <p>{trouble}</p> : <span className="sr">Loading</span>}</div>;
}
