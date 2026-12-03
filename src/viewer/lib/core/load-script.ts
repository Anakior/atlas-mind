// A vendored lib loaded on demand (/vendor/…): one <script> per URL, resolved once it ran AND the
// global it defines is there (a 200 that is not the script still rejects). A failed load is dropped,
// so a later try fetches it again.
const loads = new Map<string, Promise<void>>();

export function loadScript(src: string, ready: () => boolean): Promise<void> {
  if (ready()) return Promise.resolve();
  const pending = loads.get(src);

  if (pending) return pending;
  const load = new Promise<void>((resolve, reject) => {
    const s = document.createElement('script');

    s.src = src;
    s.onload = () => (ready() ? resolve() : reject(new Error(src)));
    s.onerror = () => {
      loads.delete(src);
      reject(new Error(src + ' load failed'));
    };
    document.head.appendChild(s);
  });

  loads.set(src, load);

  return load;
}
