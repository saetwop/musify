// Everything Musify keeps on the phone: song records, audio/cover blobs and settings (IndexedDB).
let dbp;

function db() {
  dbp ??= new Promise((resolve, reject) => {
    const req = indexedDB.open("musify", 1);
    req.onupgradeneeded = () => {
      const d = req.result;
      d.createObjectStore("tracks", { keyPath: "id" });
      d.createObjectStore("blobs");
      d.createObjectStore("kv");
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
  return dbp;
}

async function tx(store, mode, fn) {
  const d = await db();
  return new Promise((resolve, reject) => {
    const t = d.transaction(store, mode);
    const out = fn(t.objectStore(store));
    t.oncomplete = () => resolve(out && "result" in out ? out.result : undefined);
    t.onerror = () => reject(t.error);
    t.onabort = () => reject(t.error || new Error("Storage is full"));
  });
}

export const allTracks = () => tx("tracks", "readonly", (s) => s.getAll());
export const putTrack = (t) => tx("tracks", "readwrite", (s) => s.put(t));
export const getBlob = (key) => tx("blobs", "readonly", (s) => s.get(key));
export const putBlob = (key, blob) => tx("blobs", "readwrite", (s) => s.put(blob, key));
export const deleteBlob = (key) => tx("blobs", "readwrite", (s) => s.delete(key));
export const getKV = async (key, fallback) => (await tx("kv", "readonly", (s) => s.get(key))) ?? fallback;
export const setKV = (key, value) => tx("kv", "readwrite", (s) => s.put(value, key));

export async function deleteTrack(id) {
  await tx("tracks", "readwrite", (s) => s.delete(id));
  await tx("blobs", "readwrite", (s) => ["clip", "full", "dj", "cover"].forEach((k) => s.delete(`${id}:${k}`)));
}
