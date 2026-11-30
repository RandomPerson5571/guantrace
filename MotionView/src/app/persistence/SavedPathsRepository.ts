import {
  isTauriRuntime,
  readSavedPaths,
  writeSavedPaths,
} from "../../tauri/commands";

const STORE = "recordings";
const CURRENT = "current";

export class SavedPathsRepository {
  private open(): Promise<IDBDatabase> {
    return new Promise((resolve, reject) => {
      const request = window.indexedDB.open("guantrace", 1);
      request.onupgradeneeded = () => request.result.createObjectStore(STORE);
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
    });
  }

  async read(): Promise<string | null> {
    if (isTauriRuntime()) return readSavedPaths();
    const db = await this.open();
    try {
      return await new Promise<string | null>((resolve, reject) => {
        const request = db.transaction(STORE).objectStore(STORE).get(CURRENT);
        request.onsuccess = () => resolve(request.result ?? null);
        request.onerror = () => reject(request.error);
      });
    } finally {
      db.close();
    }
  }

  async write(contents: string): Promise<void> {
    if (isTauriRuntime()) return writeSavedPaths(contents);
    const db = await this.open();
    try {
      await new Promise<void>((resolve, reject) => {
        const transaction = db.transaction(STORE, "readwrite");
        transaction.oncomplete = () => resolve();
        transaction.onabort = () => reject(transaction.error);
        transaction.objectStore(STORE).put(contents, CURRENT);
      });
    } finally {
      db.close();
    }
  }
}
