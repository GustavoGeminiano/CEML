(() => {
  const dropzone = document.getElementById("quick-import-dropzone");
  const fileInput = document.getElementById("arquivos-rapidos");
  const fileList = document.getElementById("quick-import-files");
  if (!dropzone || !fileInput || !fileList) return;

  function renderSelectedFiles() {
    const files = Array.from(fileInput.files || []);
    fileList.innerHTML = "";
    if (!files.length) {
      fileList.hidden = true;
      return;
    }
    fileList.hidden = false;
    files.forEach((file) => {
      const li = document.createElement("li");
      const name = document.createElement("strong");
      name.textContent = file.name;
      const meta = document.createElement("span");
      meta.className = "muted";
      meta.textContent = ` · ${(file.size / 1024).toFixed(1)} KB`;
      li.append(name, meta);
      fileList.appendChild(li);
    });
  }

  fileInput.addEventListener("change", renderSelectedFiles);

  ["dragenter", "dragover"].forEach((evtName) => {
    dropzone.addEventListener(evtName, (evt) => {
      evt.preventDefault();
      dropzone.classList.add("is-dragover");
    });
  });

  ["dragleave", "dragend"].forEach((evtName) => {
    dropzone.addEventListener(evtName, (evt) => {
      if (evt.target === dropzone || !dropzone.contains(evt.relatedTarget)) {
        dropzone.classList.remove("is-dragover");
      }
    });
  });

  dropzone.addEventListener("drop", (evt) => {
    evt.preventDefault();
    dropzone.classList.remove("is-dragover");
    const dropped = evt.dataTransfer && evt.dataTransfer.files;
    if (!dropped || !dropped.length) return;
    if (typeof DataTransfer !== "undefined") {
      const dt = new DataTransfer();
      Array.from(dropped).forEach((f) => dt.items.add(f));
      fileInput.files = dt.files;
    }
    renderSelectedFiles();
  });

  renderSelectedFiles();
})();
