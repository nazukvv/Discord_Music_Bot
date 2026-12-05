import { useSyncExternalStore } from "react";

// «Обкладинка / Кліп»: що показувати у «Зараз грає». Вибір кожного глядача, зберігається в браузері.
// За замовчуванням кліп на комп'ютері й обкладинка на телефоні (відео — це трафік).

export type ClipMode = "clip" | "cover";

const KEY = "adolfik.clipMode";
const listeners = new Set<() => void>();

function initial(): ClipMode {
  try {
    const saved = window.localStorage.getItem(KEY);
    if (saved === "clip" || saved === "cover") return saved;
  } catch {
    // сховище може бути недоступне — тоді просто типове значення
  }
  return window.matchMedia("(hover: hover)").matches ? "clip" : "cover";
}

let mode: ClipMode = initial();

export function setClipMode(next: ClipMode): void {
  mode = next;
  try {
    window.localStorage.setItem(KEY, next);
  } catch {
    // не страшно: вибір діятиме до перезапуску Activity
  }
  for (const listener of listeners) listener();
}

export function useClipMode(): ClipMode {
  return useSyncExternalStore(
    (listener) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    () => mode,
  );
}
