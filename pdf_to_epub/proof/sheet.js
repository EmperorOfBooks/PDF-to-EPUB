const files = [];
const sheet = document.getElementById("sheet");
const picker = document.getElementById("picker");

picker.addEventListener("change", async () => {
  for (const file of picker.files) {
    files.push({
      name: file.name,
      data: await readFile(file),
      title: "", author: "", language: "", isbn: "", publisher: "", password: "", cover: null,
    });
  }
  picker.value = "";
  renderSetup();
});

function readFile(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",")[1] || "");
    reader.onerror = reject;
    reader.readAsDataURL(file);
  });
}

function renderSetup() {
  const stack = document.getElementById("stack");
  stack.innerHTML = "";
  files.forEach((entry, index) => {
    const box = document.createElement("section");
    box.className = "file";
    box.innerHTML = `<h2></h2>
      <label>Title <input data-k="title" type="text"></label>
      <label>Author <input data-k="author" type="text"></label>
      <label>Language <input data-k="language" type="text"></label>
      <label>ISBN <input data-k="isbn" type="text"></label>
      <label>Publisher <input data-k="publisher" type="text"></label>
      <label>Password <input data-k="password" type="password"></label>
      <label>Cover <input data-k="cover" type="file" accept="image/*"></label>`;
    box.querySelector("h2").textContent = entry.name;
    box.querySelectorAll("input").forEach((input) => {
      const key = input.getAttribute("data-k");
      if (key === "cover") {
        input.addEventListener("change", async () => {
          const chosen = input.files && input.files[0];
          entry.cover = chosen ? { name: chosen.name, data: await readFile(chosen) } : null;
        });
      } else {
        input.value = entry[key] || "";
        input.addEventListener("input", () => { entry[key] = input.value; });
      }
    });
    stack.appendChild(box);
  });
}

document.getElementById("make").addEventListener("click", async () => {
  if (!files.length) return;
  const stage = document.getElementById("stage");
  stage.hidden = false;
  stage.textContent = "1  sniff";
  const response = await fetch("/job", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ files }),
  });
  const result = await response.json();
  renderResult(result);
});

function renderResult(result) {
  const stage = document.getElementById("stage");
  const names = ["sniff", "extract", "order", "clean", "build", "recall", "EPUBCheck"];
  stage.textContent = names.map((name, i) => {
    const seconds = result.stages && result.stages[name];
    return `${i + 1}  ${name}${seconds != null ? "  " + seconds + "s" : ""}`;
  }).join("\n");
  const out = document.getElementById("result");
  out.hidden = false;
  out.className = "";
  out.innerHTML = "";
  (result.books || []).forEach((book) => {
    const block = document.createElement("section");
    if (!book.ok) block.className = "fail";
    if (book.cover) {
      const img = document.createElement("img");
      img.className = "cover";
      img.alt = "";
      img.src = "data:image/jpeg;base64," + book.cover;
      block.appendChild(img);
    }
    const meta = document.createElement("p");
    meta.className = "meta";
    meta.textContent = [book.title, book.author, book.language, book.isbn, book.publisher].filter(Boolean).join(" · ");
    block.appendChild(meta);
    if (book.chapters && book.chapters.length) {
      const list = document.createElement("ol");
      list.className = "chapters";
      book.chapters.forEach((chapter) => {
        const item = document.createElement("li");
        item.textContent = chapter.title + "  " + chapter.pages;
        list.appendChild(item);
      });
      block.appendChild(list);
    }
    const counts = document.createElement("p");
    counts.className = "counts";
    counts.textContent = book.recall || "";
    block.appendChild(counts);
    const check = document.createElement("pre");
    check.textContent = book.epubcheck || "";
    block.appendChild(check);
    if (book.previous) {
      const prev = document.createElement("p");
      prev.className = "fail";
      prev.textContent = "The earlier file was moved to " + book.previous;
      block.appendChild(prev);
    }
    if (book.excerpt) {
      const excerpt = document.createElement("p");
      excerpt.className = "excerpt";
      excerpt.textContent = book.excerpt;
      block.appendChild(excerpt);
    }
    (book.warnings || []).forEach((text) => {
      const p = document.createElement("p");
      if (/recall|EPUBCheck|failed|moved/i.test(text)) p.className = "warn-bad";
      p.textContent = text;
      block.appendChild(p);
    });
    if (book.message && !book.ok) {
      const p = document.createElement("p");
      p.className = "fail";
      p.textContent = book.message;
      block.appendChild(p);
    }
    out.appendChild(block);
  });
  document.getElementById("open").hidden = !result.folder;
  document.getElementById("open").onclick = () => fetch("/open", { method: "POST" });
}
