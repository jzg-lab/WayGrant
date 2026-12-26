// Carry the original idempotency key across the rename, including requests with a lost reply.
export function readPendingRequest(storage: Storage, key: string): string | null {
  const current = storage.getItem(key);
  if (current !== null) return current;
  const previousKey = key.replace(/^waygrant-/, "my-vps-");
  const previous = storage.getItem(previousKey);
  if (previous !== null) {
    storage.setItem(key, previous);
    storage.removeItem(previousKey);
  }
  return previous;
}
