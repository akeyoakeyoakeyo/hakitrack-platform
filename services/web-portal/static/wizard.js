// SC-01: six-step intake wizard. State lives client-side; one multipart POST at the end, rendered into #wizard-body.
function wizard(startStep, lang) {
  return {
    step: startStep, error: "", busy: false, files: [],
    f: { preferred_lang: lang, consent: false, full_name: "", phone: "", national_id: "", email: "", advocate_name: "", advocate_lsk_no: "",
         advocate_firm: "", category: "FAILURE_TO_ACCOUNT", amount_kes: "", narrative: "" },
    init() {},
    msg(k) { return this.$root.dataset[k]; },
    valid() {
      this.error = "";
      if (this.step === 2 && !this.f.consent) { this.error = this.msg("msgConsent"); return false; }
      const need = { 3: ["full_name", "phone", "national_id", "advocate_name", "advocate_lsk_no"], 4: ["category", "narrative"] }[this.step] || [];
      if (need.some(k => !String(this.f[k]).trim()) || (this.step === 4 && this.f.narrative.trim().length < 20)) { this.error = this.msg("msgRequired"); return false; }
      return true;
    },
    next() { if (this.valid()) this.step++; }, back() { this.error = ""; if (this.step > 1) this.step--; },
    async addFiles(ev) {
      for (const file of ev.target.files) { const r = await compressImage(file); this.files.push({ blob: r.file, name: r.file.name, note: r.note, type: "OTHER" }); }
      ev.target.value = "";
    },
    async submit() {
      if (!this.f.consent) { this.error = this.msg("msgConsent"); return; }
      this.busy = true;
      const fd = new FormData();
      for (const [k, v] of Object.entries(this.f)) fd.append(k, typeof v === "boolean" ? (v ? "true" : "") : v);
      for (const it of this.files) { fd.append("files", it.blob, it.name); fd.append("artifact_types", it.type); }
      const body = document.getElementById("wizard-body");
      const res = await fetch("/intake/wizard/step-submit/", { method: "POST", body: fd });
      const html = await res.text();
      if (res.ok) { body.removeAttribute("x-data"); body.innerHTML = html; }
      else { this.busy = false; const m = new DOMParser().parseFromString(html, "text/html").querySelector("[data-testid=error-box] p:nth-of-type(2)"); this.error = m ? m.textContent : "Error"; }
    },
  };
}
