// Runs before a page's own scripts, in every frame of Alfred's browser window. Whatever a script
// tries to send asks Alfred first. WebKit's own rules can't do this: to them, every request from
// a script looks like one that only reads.
(() => {
  const handler = webkit.messageHandlers.gate;
  const post = handler.postMessage.bind(handler);
  // Kept from before the page can change them, and never given to it.
  const { apply, construct, defineProperty, getOwnPropertyDescriptor } = Reflect;
  const call = (f, self, ...args) => apply(f, self, args);
  const getter = (type, key) => getOwnPropertyDescriptor(type.prototype, key).get;
  const NativeRequest = Request;
  const NativeURL = URL;
  const NativeError = TypeError;
  const NativeProgress = ProgressEvent;
  const text = String;
  const upper = String.prototype.toUpperCase;
  const then = Promise.prototype.then;
  const read = WeakMap.prototype.get;
  const write = WeakMap.prototype.set;
  const dispatch = EventTarget.prototype.dispatchEvent;
  const methodOf = getter(Request, "method");
  const urlOf = getter(Request, "url");
  const hrefOf = getter(URL, "href");
  const baseOf = getter(Node, "baseURI");
  const page = document;

  const onlyReads = (method) => {
    const name = call(upper, method);
    return name === "GET" || name === "HEAD" || name === "OPTIONS";
  };
  const full = (url) => {
    try {
      return call(hrefOf, new NativeURL(url, call(baseOf, page)));
    } catch {
      return text(url);
    }
  };
  // A page may wrap these again, as many do. It still can't get past them.
  const put = (owner, key, value) =>
    defineProperty(owner, key, { value, writable: true, configurable: false });

  const nativeFetch = window.fetch;
  put(window, "fetch", async function fetch(input, init) {
    const request = construct(NativeRequest, init === undefined ? [input] : [input, init]);
    const method = call(methodOf, request);
    if (!onlyReads(method) && !(await post({ method, url: call(urlOf, request), quiet: false }))) {
      throw new NativeError("Load failed");
    }
    return call(nativeFetch, window, request);
  });

  const { open: nativeOpen, send: nativeSend, abort: nativeAbort } = XMLHttpRequest.prototype;
  const details = new WeakMap();
  put(
    XMLHttpRequest.prototype,
    "open",
    function open(method, url, wait = true, user = null, password = null) {
      method = text(method);
      url = full(text(url));
      call(write, details, this, { method, url, wait: !!wait });
      return call(nativeOpen, this, method, url, !!wait, user, password);
    },
  );
  put(XMLHttpRequest.prototype, "send", function send(body) {
    const request = call(read, details, this);
    if (!request || onlyReads(request.method)) {
      return call(nativeSend, this, body);
    }
    const answer = post({ method: request.method, url: request.url, quiet: false });
    if (!request.wait) {
      // There is no way to ask and wait here, so these are never sent.
      throw new NativeError("Load failed");
    }
    call(then, answer, (allowed) => {
      if (allowed) {
        call(nativeSend, this, body);
        return;
      }
      call(nativeAbort, this);
      call(dispatch, this, new NativeProgress("error"));
      call(dispatch, this, new NativeProgress("loadend"));
    });
  });

  const nativeBeacon = navigator.sendBeacon;
  put(Navigator.prototype, "sendBeacon", function sendBeacon(url, data) {
    url = full(text(url));
    // Beacons only report. No page shows anything based on one.
    call(then, post({ method: "POST", url, quiet: true }), (allowed) => {
      if (allowed) call(nativeBeacon, navigator, url, data);
    });
    return true;
  });

  // These send from places this script can't reach.
  for (const name of ["Worker", "SharedWorker", "WebTransport"]) {
    if (name in window) {
      put(
        window,
        name,
        class {
          constructor() {
            throw new NativeError("Not available.");
          }
        },
      );
    }
  }
})();
