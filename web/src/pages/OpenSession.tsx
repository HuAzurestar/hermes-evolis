import { linkClass } from "./readViews.js";

// Hermes Desktop's generic open handler maps this single segment to a saved chat.
// Do not feed non-Hermes IDs into it: a reserved route could open an unrelated view.
const storedHermesId = /^[0-9]{8}_[0-9]{6}_[0-9a-f]{6}$/;

export function OpenSession({ id }: { id: string | null }) {
  if (!id || !storedHermesId.test(id)) return null;
  return (
    <a
      className={linkClass}
      href={`hermes://open/${id}`}
      title="Open in Hermes Desktop with the matching Profile selected"
    >
      Open Session
    </a>
  );
}
