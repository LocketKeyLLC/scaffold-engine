// §17.2720 (review-1212 clients3-1) — one way to answer a parked step.
//
// POST /jobs/{id}/decide binds an approval to the frame the operator READ
// (§17.1681): a frame_id that is no longer parked answers 409, and since
// §17.2595 a `run` answer with no frame_id answers 428. The Plan drawer sent
// no frame_id, so it skipped the guard: a redraft parked while the drawer was
// open ran commands the operator never saw. Every decide call in the SPA now
// builds its body here (the frame's own frame_id travels with every answer),
// and every caller treats "the frame moved" the same way: re-read, show the
// current frame, never retry the old answer.
import * as api from "./api.js";

/** Pure: the decide body for an answer to `frame` (the awaiting_decision frame on screen). */
export function decideBody(frame, { choice, note, inputs, delegate } = {}) {
  const f = frame || {};
  const body = { node_key: f.node_key };
  if (choice != null) body.choice = choice;
  if (delegate) body.delegate = true;
  const n = typeof note === "string" ? note.trim() : "";
  body.note = n || null;
  body.inputs = inputs && Object.keys(inputs).length ? inputs : null;
  body.frame_id = f.frame_id || null;
  return body;
}

/** Pure: did the server refuse because the parked frame is not the one this answer was for? */
export function frameMoved(e) {
  if (!e || typeof e !== "object") return false;
  if (e.status === 428) return true;
  const d = e.data && typeof e.data === "object" && !Array.isArray(e.data) ? e.data : null;
  return e.status === 409 && !!d && ("frame_id" in d || "withdrawn" in d);
}

export const FRAME_MOVED_MSG = "The step changed since you opened it — showing what is parked now. Read it and answer again.";

/** POST the answer for `frame`. */
export function postDecide(jobId, frame, opts) {
  return api.post(`/jobs/${jobId}/decide`, decideBody(frame, opts));
}
