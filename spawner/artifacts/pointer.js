// Put into every page of a published artifact (artifacts.py's site()), so labb, which shows the page
// in a frame, can ask for a change to one part of it. It only talks to the frame's parent:
//   in:  {type: "labb:hello"}            → it says it's here ("labb:ready")
//        {type: "labb:point", on: bool}  → pointing on or off: the part under the mouse is outlined,
//                                          and a click picks it instead of doing what it would
//   out: {type: "labb:ready"}
//        {type: "labb:pointed", part}     a part picked: {tag, text, path}
//        {type: "labb:point-off"}         pointing stopped here (Esc)
//        {type: "labb:selected", text}    text selected on the page
// What it sends is only ever a suggestion the person sees before anything is asked.
(function () {
  if (window.parent === window || window.__labbPointer) return;
  window.__labbPointer = true;
  var pointing = false, box = null, under = null;

  function post(message) {
    try { window.parent.postMessage(message, "*"); } catch (e) {}
  }
  function clean(text, length) {
    return String(text || "").replace(/\s+/g, " ").trim().slice(0, length);
  }
  // A short CSS path to it: its id if it has one, else up to four steps of tag, classes and position
  function path(el) {
    var steps = [];
    while (el && el.nodeType === 1 && el !== document.body && steps.length < 4) {
      if (el.id) { steps.unshift("#" + el.id); break; }
      var step = el.tagName.toLowerCase();
      var classes = (typeof el.className === "string" ? el.className : "").trim().split(/\s+/).filter(function (c) {
        return c && c.length < 24 && !/[:\[\]/]/.test(c);
      }).slice(0, 2);
      if (classes.length) step += "." + classes.join(".");
      var parent = el.parentElement;
      if (parent) {
        var same = Array.prototype.filter.call(parent.children, function (c) { return c.tagName === el.tagName; });
        if (same.length > 1) step += ":nth-of-type(" + (same.indexOf(el) + 1) + ")";
      }
      steps.unshift(step);
      el = parent;
    }
    return steps.join(" > ").slice(0, 200);
  }
  function describe(el) {
    var text = el.innerText || el.getAttribute("aria-label") || el.getAttribute("alt") || el.getAttribute("title") || "";
    return { tag: el.tagName.toLowerCase(), text: clean(text, 200), path: path(el) };
  }
  function outline(el) {
    if (!box) {
      box = document.createElement("div");
      box.setAttribute("aria-hidden", "true");
      box.style.cssText = "position:fixed;z-index:2147483647;pointer-events:none;border:2px solid #ffd400;" +
        "background:rgba(255,212,0,.14);border-radius:3px;transition:all .06s ease-out";
      document.documentElement.appendChild(box);
    }
    var r = el.getBoundingClientRect();
    box.style.display = "block";
    box.style.left = r.left - 2 + "px"; box.style.top = r.top - 2 + "px";
    box.style.width = r.width + 4 + "px"; box.style.height = r.height + 4 + "px";
  }
  function setPointing(on) {
    pointing = on;
    document.documentElement.style.cursor = on ? "crosshair" : "";
    if (!on && box) box.style.display = "none";
    if (!on) under = null;
  }

  document.addEventListener("mousemove", function (event) {
    if (!pointing || !(event.target instanceof Element) || event.target === document.documentElement) return;
    under = event.target;
    outline(under);
  }, true);
  document.addEventListener("click", function (event) {
    if (!pointing) return;
    event.preventDefault();
    event.stopPropagation();
    var picked = event.target instanceof Element ? event.target : under;
    setPointing(false);
    if (picked) post({ type: "labb:pointed", part: describe(picked) });
  }, true);
  document.addEventListener("keydown", function (event) {
    if (pointing && event.key === "Escape") {
      setPointing(false);
      post({ type: "labb:point-off" });
    }
  }, true);
  document.addEventListener("mouseup", function () {
    if (pointing) return;
    var text = clean(window.getSelection && window.getSelection().toString(), 500);
    if (text) post({ type: "labb:selected", text: text });
  });
  window.addEventListener("message", function (event) {
    if (event.source !== window.parent || !event.data || typeof event.data !== "object") return;
    if (event.data.type === "labb:hello") post({ type: "labb:ready" });
    if (event.data.type === "labb:point") setPointing(!!event.data.on);
  });
  post({ type: "labb:ready" });
})();
