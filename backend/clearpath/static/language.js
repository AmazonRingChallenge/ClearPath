// The language buttons at the bottom of a page, and the choice on the Display page. Without this script
// they still work. With it the page comes back where it was, including what's after the # in its address,
// which is never sent to the server (on /join it's the secret part of an invitation).
for (const form of document.querySelectorAll("form.languages")) {
  form.onsubmit = async (event) => {
    // A page that answered a form can't be loaded again. Then the server sends the person on.
    if (form.elements.back.value !== location.pathname + location.search) return;
    event.preventDefault();
    const choice = new URLSearchParams(new FormData(form, event.submitter));
    try {
      const res = await fetch(form.action, { method: "POST", body: choice, redirect: "manual" });
      if (res.type !== "opaqueredirect") throw new Error();
      location.reload();
    } catch {
      form.submit(); // shows the browser's own message about the connection
    }
  };
  for (const input of form.querySelectorAll("input[type=radio]")) input.onchange = () => form.requestSubmit();
}
