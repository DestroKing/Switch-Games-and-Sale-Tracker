import { BASE } from "./state.js";

/** Every fetch goes through here so a backend fault is VISIBLE.
 *  An {error} body with HTTP 200 would be dereferenced as data, turning any
 *  failure into a JavaScript type error rendered as content. */
export async function api(path, options) {
  const response = await fetch(BASE + path, options);
  const body = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(body?.error || `${response.status} ${response.statusText}`);
  }
  return body;
}
