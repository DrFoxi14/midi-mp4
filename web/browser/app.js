import { Midi } from "@tonejs/midi";
import JSZip from "jszip";

(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const SATB = ["Soprano", "Alto", "Tenor", "Bass"];
  const VOICE_TERMS = {
    Soprano: ["soprano", "sop", "s."],
    Alto: ["alto", "contralto", "alt", "a."],
    Tenor: ["tenor", "ten", "t."],
    Bass: ["bass", "basso", "baritone", "b."]
  };
  const state = {
    score: null,
    osmd: null,
    audioContext: null,
    audioBus: null,
    activeNodes: [],
    animationFrame: 0,
    playbackStart: 0,
    playbackDuration: 0,
    sourceXml: "",
    sourceName: "",
    sourceType: "",
    lastCursorQ: 0,
    captureDestination: null,
    videoRecorder: null,
    videoRecording: false,
    videoUrl: null,
    videoSystemTrace: [],
    lastVoiceColorCounts: {},
    lastMetronomeTicks: 0,
    voiceGainNodes: {},
    lastScheduledVoiceCounts: {},
    lastAppliedVoiceLevels: {},
    lastAppliedVoicePans: {},
    mixStorageKey: null,
    mixStorageStatus: "Mixul se salvează local pentru fiecare partitură."
  };

  function canonicalVoice(name) {
    const low = String(name || "").toLowerCase().replace(/[^a-z.]/g, "");
    for (const [voice, terms] of Object.entries(VOICE_TERMS)) {
      if (terms.some((term) => low.includes(term.replace(/ /g, "")))) return voice;
    }
    return null;
  }

  function childText(node, name) {
    const child = [...(node?.children || [])].find((item) => item.localName === name);
    return child?.textContent?.trim() || "";
  }

  function parseXml(xmlText, sourceName) {
    const doc = new DOMParser().parseFromString(xmlText, "application/xml");
    if (doc.querySelector("parsererror")) throw new Error("Fișierul XML nu este valid sau este corupt.");
    const root = doc.documentElement;
    if (!root || !["score-partwise", "score-timewise"].includes(root.localName)) {
      throw new Error("Fișierul nu pare să fie un document MusicXML partwise.");
    }
    if (root.localName === "score-timewise") {
      throw new Error("MusicXML timewise nu este încă suportat. Exportă partitura ca MusicXML partwise.");
    }

    const partNamesById = new Map();
    const partList = [...root.children].find((node) => node.localName === "part-list");
    for (const item of [...(partList?.children || [])].filter((node) => node.localName === "score-part")) {
      const id = item.getAttribute("id");
      const displayName = childText(item, "part-name") || id || "Part";
      if (id) partNamesById.set(id, displayName);
    }

    const partNodes = [...root.children].filter((node) => node.localName === "part");
    if (!partNodes.length) throw new Error("Partitura nu conține părți muzicale.");
    const rawNames = partNodes.map((part, index) =>
      partNamesById.get(part.getAttribute("id")) || part.getAttribute("id") || "Part " + (index + 1)
    );

    const rawNotes = [];
    const tempoMarks = [];
    const groupInfo = new Map();
    const clefsByPart = new Map();
    const measureTimelineByIndex = new Map();
    let totalQuarters = 0;

    for (let partIndex = 0; partIndex < partNodes.length; partIndex++) {
      const part = partNodes[partIndex];
      const partName = rawNames[partIndex];
      let divisions = 1;
      let partOffset = 0;
      let meterNumerator = 4;
      let meterDenominator = 4;
      const staffClefs = new Map();
      const measures = [...part.children].filter((node) => node.localName === "measure");

      for (let measureIndex = 0; measureIndex < measures.length; measureIndex++) {
        const measure = measures[measureIndex];
        const measureStartQ = partOffset;
        const measureNumber = measure.getAttribute("number") || String(measureIndex + 1);
        let cursor = 0;
        let lastOnset = 0;
        let measureEnd = 0;

        for (const element of [...measure.children]) {
          if (element.localName === "attributes") {
            const nextDivisions = Number(childText(element, "divisions"));
            if (Number.isFinite(nextDivisions) && nextDivisions > 0) divisions = nextDivisions;
            for (const clefNode of [...element.children].filter((node) => node.localName === "clef")) {
              const staffNumber = String(clefNode.getAttribute("number") || "1");
              const sign = childText(clefNode, "sign").toUpperCase();
              if (sign) staffClefs.set(staffNumber, sign);
            }
            const timeNode = [...element.children].find((node) => node.localName === "time");
            if (timeNode) {
              const beatsText = childText(timeNode, "beats");
              const beatType = Number(childText(timeNode, "beat-type"));
              const numerator = beatsText.split("+").map((part) => Number(part.trim()))
                .filter((value) => Number.isFinite(value) && value > 0)
                .reduce((sum, value) => sum + value, 0);
              if (numerator > 0 && Number.isFinite(beatType) && beatType > 0) {
                meterNumerator = numerator;
                meterDenominator = beatType;
              }
            }
            continue;
          }

          if (element.localName === "backup" || element.localName === "forward") {
            const amount = Number(childText(element, "duration")) / divisions;
            if (Number.isFinite(amount) && amount >= 0) {
              cursor = element.localName === "backup" ? Math.max(0, cursor - amount) : cursor + amount;
              measureEnd = Math.max(measureEnd, cursor);
            }
            continue;
          }

          if (element.localName === "direction") {
            const directionOffset = Number(childText(element, "offset") || 0) / divisions;
            const soundNode = [...element.children].find((node) => node.localName === "sound");
            const soundTempo = Number(soundNode?.getAttribute("tempo"));
            const metro = element.getElementsByTagNameNS("*", "per-minute")[0];
            const metroTempo = Number(metro?.textContent);
            const bpm = Number.isFinite(soundTempo) && soundTempo > 0 ? soundTempo : metroTempo;
            if (Number.isFinite(bpm) && bpm >= 20 && bpm <= 400) {
              tempoMarks.push({ start_q: Math.max(0, partOffset + cursor + directionOffset), bpm });
            }
            continue;
          }

          if (element.localName !== "note") continue;
          const durationRaw = Number(childText(element, "duration"));
          const durationQ = Number.isFinite(durationRaw) ? Math.max(0, durationRaw / divisions) : 0;
          const isChordTone = [...element.children].some((node) => node.localName === "chord");
          const startLocal = isChordTone ? lastOnset : cursor;
          if (!isChordTone) {
            lastOnset = cursor;
            cursor += durationQ;
          }
          measureEnd = Math.max(measureEnd, startLocal + durationQ, cursor);
          if (durationQ <= 0) continue;

          const staffNumber = String(childText(element, "staff") || "1");
          const voiceId = String(childText(element, "voice") || "1");
          const groupKey = partIndex + ":" + staffNumber + ":" + voiceId;
          if (!groupInfo.has(groupKey)) {
            groupInfo.set(groupKey, {
              key: groupKey, part_index: partIndex, part_name: partName,
              staff: staffNumber, voice_id: voiceId, pitches: []
            });
          }
          const lyricEntries = [...element.children]
            .filter((node) => node.localName === "lyric")
            .map((lyricNode) => {
              const text = [...lyricNode.children]
                .filter((node) => node.localName === "text")
                .map((node) => node.textContent?.trim() || "")
                .filter(Boolean)
                .join("");
              return {
                verse: String(lyricNode.getAttribute("number") || "1"),
                text,
                syllabic: childText(lyricNode, "syllabic") || "single"
              };
            })
            .filter((lyric) => lyric.text);

          const restNode = [...element.children].find((node) => node.localName === "rest");
          if (restNode) {
            rawNotes.push({
              group_key: groupKey, part_name: partName, pitch: null,
              start_q: partOffset + startLocal, duration_q: durationQ,
              is_rest: true, tie: null, lyrics: [],
              measure: measureNumber
            });
            continue;
          }

          const pitchNode = [...element.children].find((node) => node.localName === "pitch");
          if (!pitchNode) continue;
          const step = childText(pitchNode, "step").toUpperCase();
          const octave = Number(childText(pitchNode, "octave"));
          const alter = Number(childText(pitchNode, "alter") || 0);
          const base = { C: 0, D: 2, E: 4, F: 5, G: 7, A: 9, B: 11 }[step];
          if (base === undefined || !Number.isFinite(octave)) continue;
          const pitch = (octave + 1) * 12 + base + alter;
          groupInfo.get(groupKey).pitches.push(pitch);

          const tieElements = [
            ...[...element.children].filter((node) => node.localName === "tie"),
            ...(element.getElementsByTagNameNS("*", "tied") ? [...element.getElementsByTagNameNS("*", "tied")] : [])
          ];
          const tieTypes = new Set(tieElements.map((node) => node.getAttribute("type")).filter(Boolean));
          const tie = tieTypes.has("start") && tieTypes.has("stop") ? "continue"
            : tieTypes.has("start") ? "start" : tieTypes.has("stop") ? "stop" : null;

          rawNotes.push({
            group_key: groupKey, part_name: partName, pitch,
            start_q: partOffset + startLocal, duration_q: durationQ,
            is_rest: false, tie, lyrics: lyricEntries,
            measure: measureNumber
          });
        }

        const measureData = {
          index: measureIndex,
          number: measureNumber,
          start_q: measureStartQ,
          end_q: measureStartQ + Math.max(measureEnd, cursor),
          numerator: meterNumerator,
          denominator: meterDenominator
        };
        const existingMeasure = measureTimelineByIndex.get(measureIndex);
        if (!existingMeasure) {
          measureTimelineByIndex.set(measureIndex, measureData);
        } else {
          existingMeasure.start_q = Math.min(existingMeasure.start_q, measureData.start_q);
          existingMeasure.end_q = Math.max(existingMeasure.end_q, measureData.end_q);
          if (partIndex === 0) {
            existingMeasure.number = measureData.number;
            existingMeasure.numerator = measureData.numerator;
            existingMeasure.denominator = measureData.denominator;
          }
        }
        partOffset += Math.max(measureEnd, cursor);
      }

      totalQuarters = Math.max(totalQuarters, partOffset);
      clefsByPart.set(partIndex, staffClefs);
    }

    const median = (values) => {
      const ordered = [...values].sort((a, b) => a - b);
      if (!ordered.length) return 0;
      const mid = Math.floor(ordered.length / 2);
      return ordered.length % 2 ? ordered[mid] : (ordered[mid - 1] + ordered[mid]) / 2;
    };
    const groups = [...groupInfo.values()].map((group) => {
      const clef = clefsByPart.get(group.part_index)?.get(group.staff) || "";
      return { ...group, clef_sign: clef, median_pitch: median(group.pitches) };
    });
    const groupsPerPart = new Map();
    for (const group of groups) groupsPerPart.set(group.part_index, (groupsPerPart.get(group.part_index) || 0) + 1);

    const assignment = new Map();
    const usedVoices = new Set();
    const assign = (group, voice) => {
      if (!group || !voice || usedVoices.has(voice) || assignment.has(group.key)) return false;
      assignment.set(group.key, voice);
      usedVoices.add(voice);
      return true;
    };

    for (const group of groups) {
      if (groupsPerPart.get(group.part_index) !== 1) continue;
      assign(group, canonicalVoice(group.part_name));
    }

    for (const sign of ["G", "F"]) {
      const candidates = groups
        .filter((group) => group.clef_sign === sign && !assignment.has(group.key))
        .sort((a, b) => b.median_pitch - a.median_pitch);
      const voicePair = sign === "G" ? ["Soprano", "Alto"] : ["Tenor", "Bass"];
      for (let index = 0; index < Math.min(candidates.length, voicePair.length); index++) {
        assign(candidates[index], voicePair[index]);
      }
    }

    const remaining = groups.filter((group) => !assignment.has(group.key))
      .sort((a, b) => b.median_pitch - a.median_pitch);
    const fallbackVoices = SATB.filter((voice) => !usedVoices.has(voice));
    for (let index = 0; index < remaining.length && index < fallbackVoices.length; index++) {
      assign(remaining[index], fallbackVoices[index]);
    }
    for (let index = 0; index < groups.length; index++) {
      const group = groups[index];
      if (!assignment.has(group.key)) assignment.set(group.key, "Part " + (index + 1));
    }

    const names = {};
    const voiceMetadata = {};
    for (const group of groups) {
      const voice = assignment.get(group.key);
      const groupCount = groupsPerPart.get(group.part_index) || 1;
      const displayName = groupCount > 1
        ? group.part_name + " · voce " + group.voice_id + " · portativ " + group.staff
        : group.part_name;
      names[voice] = displayName;
      voiceMetadata[voice] = {
        part_index: group.part_index,
        staff: group.staff,
        voice_id: group.voice_id,
        clef_sign: group.clef_sign || (voice === "Soprano" || voice === "Alto" ? "G"
          : voice === "Tenor" || voice === "Bass" ? "F" : "")
      };
    }

    const notes = rawNotes.map((event) => ({
      voice: assignment.get(event.group_key),
      part_name: event.part_name,
      pitch: event.pitch,
      start_q: event.start_q,
      duration_q: event.duration_q,
      is_rest: event.is_rest,
      tie: event.tie,
      lyrics: event.lyrics || [],
      measure: event.measure,
      staff: groupInfo.get(event.group_key)?.staff,
      voice_id: groupInfo.get(event.group_key)?.voice_id
    })).filter((event) => event.voice);

    notes.sort((a, b) => a.start_q - b.start_q || a.voice.localeCompare(b.voice) || (a.pitch ?? -1) - (b.pitch ?? -1));
    const uniqueTempos = new Map();
    tempoMarks.sort((a, b) => a.start_q - b.start_q).forEach((item) => uniqueTempos.set(item.start_q.toFixed(5), item));
    let tempos = [...uniqueTempos.values()].sort((a, b) => a.start_q - b.start_q);
    if (!tempos.length || tempos[0].start_q > 0) tempos.unshift({ start_q: 0, bpm: tempos[0]?.bpm || 100 });

    const measureTimeline = [...measureTimelineByIndex.values()].sort((a, b) => a.start_q - b.start_q);
    const title = childText([...root.children].find((node) => node.localName === "work"), "work-title")
      || childText(root, "movement-title")
      || sourceName.replace(/\.[^.]+$/, "");
    const voiceOrder = SATB.filter((voice) => Object.prototype.hasOwnProperty.call(names, voice));
    return {
      title, part_names: names, voice_order: voiceOrder, voice_metadata: voiceMetadata,
      notes, tempos, measures: measureTimeline, total_quarters: totalQuarters,
      note_count: notes.filter((event) => !event.is_rest && event.pitch !== null).length,
      voices_found: voiceOrder.filter((voice) => notes.some((event) => event.voice === voice))
    };
  }
  async function getXmlFromFile(file) {
    const ext = file.name.toLowerCase().split(".").pop();
    if (ext === "xml" || ext === "musicxml") return await file.text();
    if (ext !== "mxl") throw new Error("Format nesuportat. Alege .musicxml, .xml sau .mxl. Fișierele .mscz nu sunt suportate în browser.");
    const zip = await JSZip.loadAsync(file);
    const containerFile = zip.file("META-INF/container.xml");
    if (!containerFile) throw new Error("Arhiva MXL nu conține META-INF/container.xml.");
    const containerText = await containerFile.async("text");
    const containerDoc = new DOMParser().parseFromString(containerText, "application/xml");
    const rootfile = containerDoc.getElementsByTagNameNS("*", "rootfile")[0];
    const rootPath = rootfile?.getAttribute("full-path");
    let xmlFile = rootPath ? zip.file(rootPath) : null;
    if (!xmlFile) {
      const candidates = Object.keys(zip.files).filter((name) => /\.(musicxml|xml)$/i.test(name) && !zip.files[name].dir);
      if (!candidates.length) throw new Error("Nu am găsit documentul MusicXML în arhiva MXL.");
      xmlFile = zip.file(candidates[0]);
    }
    const xml = await xmlFile.async("text");
    if (xml.length > 150 * 1024 * 1024) throw new Error("MusicXML-ul extras depășește limita de 150 MB.");
    return xml;
  }

  function scaleTempos(tempos, referenceBpm) {
    const sourceBpm = tempos.find((item) => item.start_q <= 0)?.bpm || 100;
    const factor = referenceBpm / sourceBpm;
    return tempos.map((item) => ({ start_q: item.start_q, bpm: item.bpm * factor }));
  }

  function secondsAtQuarter(positionQ, tempos) {
    if (positionQ <= 0) return 0;
    const ordered = [...tempos].sort((a, b) => a.start_q - b.start_q);
    if (!ordered.length) ordered.push({ start_q: 0, bpm: 100 });
    if (ordered[0].start_q > 0) ordered.unshift({ start_q: 0, bpm: ordered[0].bpm });
    let seconds = 0;
    for (let index = 0; index < ordered.length; index++) {
      const item = ordered[index];
      const start = Math.max(0, item.start_q);
      const end = ordered[index + 1]?.start_q ?? positionQ;
      if (positionQ <= start) break;
      const segmentEnd = Math.min(positionQ, end);
      if (segmentEnd > start) seconds += (segmentEnd - start) * 60 / item.bpm;
      if (positionQ <= end) break;
    }
    return seconds;
  }

  function quartersAtSeconds(seconds, tempos) {
    let remaining = Math.max(0, seconds);
    const ordered = [...(tempos || [])].sort((a, b) => a.start_q - b.start_q);
    if (!ordered.length) ordered.push({ start_q: 0, bpm: 100 });
    if (ordered[0].start_q > 0) ordered.unshift({ start_q: 0, bpm: ordered[0].bpm });
    for (let index = 0; index < ordered.length; index++) {
      const current = ordered[index];
      const next = ordered[index + 1];
      const span = next ? Math.max(0, next.start_q - current.start_q) : Infinity;
      const segmentSeconds = span * 60 / current.bpm;
      if (remaining <= segmentSeconds) return current.start_q + remaining * current.bpm / 60;
      remaining -= segmentSeconds;
    }
    return 0;
  }

  function cursorQuarter(cursor) {
    const iterator = cursor && (cursor.iterator || cursor.Iterator);
    const stamp = iterator && (
      iterator.currentTimeStamp || iterator.CurrentSourceTimestamp ||
      iterator.currentSourceTimestamp || iterator.CurrentTimeStamp
    );
    if (!stamp) return 0;
    if (Number.isFinite(stamp.RealValue)) return stamp.RealValue * 4;
    if (Number.isFinite(stamp.realValue)) return stamp.realValue * 4;
    if (Number.isFinite(stamp.numerator) && Number.isFinite(stamp.denominator)) {
      return (stamp.numerator / stamp.denominator) * 4;
    }
    return 0;
  }

  function syncCursor(positionQ) {
    const cursor = state.osmd && state.osmd.cursor;
    if (!cursor || typeof cursor.next !== "function") return;
    try {
      if (positionQ < state.lastCursorQ - 0.15) cursor.reset();
      let current = cursorQuarter(cursor);
      let steps = 0;
      const tolerance = 0.035;
      while (current < positionQ - tolerance && steps++ < 2500) {
        const before = current;
        cursor.next();
        const next = cursorQuarter(cursor);
        if (next > positionQ + tolerance) {
          cursor.previous?.();
          current = cursorQuarter(cursor);
          break;
        }
        current = next;
        if (current <= before && steps > 128) break;
      }
      cursor.update?.();
      state.lastCursorQ = positionQ;
      $("cursor-label").textContent = "Cursor: " + positionQ.toFixed(1) + " bătăi";
    } catch (error) {
      console.warn("Cursor sync failed", error);
    }
  }

  function collapseTies(events) {
    const ordered = events.filter((event) => !event.is_rest && event.pitch !== null)
      .sort((a, b) => a.voice.localeCompare(b.voice) || a.pitch - b.pitch || a.start_q - b.start_q);
    const output = [];
    const open = new Map();
    for (const event of ordered) {
      const key = event.voice + ":" + event.pitch;
      const previous = open.get(key);
      if (previous && Math.abs(previous.start_q + previous.duration_q - event.start_q) < 1e-5 && ["stop", "continue"].includes(event.tie)) {
        previous.duration_q += event.duration_q;
        previous.tie = event.tie;
        if (event.tie === "stop") open.delete(key);
        else open.set(key, previous);
        continue;
      }
      const copy = { ...event };
      output.push(copy);
      if (event.tie === "start" || event.tie === "continue") open.set(key, copy);
      else if (event.tie === "stop") open.delete(key);
    }
    return output.sort((a, b) => a.start_q - b.start_q || a.voice.localeCompare(b.voice) || a.pitch - b.pitch);
  }

  function formatTime(seconds) {
    const safe = Math.max(0, Math.floor(seconds || 0));
    return String(Math.floor(safe / 60)).padStart(2, "0") + ":" + String(safe % 60).padStart(2, "0");
  }

  function choirCueAtQuarter(positionQ, voices = selectedVoices()) {
    if (!state.score) return {
      measureLabel: "Măsură —",
      beatLabel: "Bătaie —",
      lyricText: "",
      measureProgress: 0
    };
    const q = Math.max(0, Number(positionQ) || 0);
    const measures = state.score.measures || [];
    let measure = measures.find((item) => q >= item.start_q - 1e-4 && q < item.end_q - 1e-4);
    if (!measure && measures.length) {
      measure = q < measures[0].start_q ? measures[0] : measures[measures.length - 1];
    }
    const numerator = Math.max(1, Number(measure?.numerator) || 4);
    const denominator = Math.max(1, Number(measure?.denominator) || 4);
    const measureStart = Number(measure?.start_q) || 0;
    const measureEnd = Math.max(measureStart + 0.001, Number(measure?.end_q) || measureStart + numerator * 4 / denominator);
    const measureOffset = Math.max(0, q - measureStart);
    const measureLength = Math.max(0.001, measureEnd - measureStart);
    let beatLabel;

    // In compound 6/8, 9/8 and 12/8, show both the conductor's dotted-quarter
    // pulse and the internal eighth-note subdivision.
    if (denominator === 8 && numerator >= 6 && numerator % 3 === 0) {
      const groupLength = 3 * 4 / denominator;
      const groupCount = numerator / 3;
      const pulse = Math.min(groupCount, Math.floor(measureOffset / groupLength) + 1);
      const subdivision = Math.min(3, Math.floor((measureOffset % groupLength) / (4 / denominator)) + 1);
      beatLabel = "Pulsul " + pulse + "/" + groupCount + " · subdiviziunea " + subdivision + "/3";
    } else {
      const beatLength = 4 / denominator;
      const beat = Math.min(numerator, Math.floor(measureOffset / beatLength) + 1);
      beatLabel = "Bătaia " + beat + "/" + numerator;
    }

    const lyricByText = new Map();
    for (const voice of voices) {
      const lyricEvents = (state.score.notes || [])
        .filter((event) => event.voice === voice && !event.is_rest && event.lyrics?.some((lyric) => lyric.text))
        .sort((a, b) => a.start_q - b.start_q);
      if (!lyricEvents.length) continue;
      let active = null;
      for (const event of lyricEvents) {
        if (event.start_q <= q + 1e-4) active = event;
        else break;
      }
      if (!active) active = lyricEvents[0];
      const lyric = active.lyrics.find((item) => item.text);
      if (!lyric) continue;
      const suffix = ["begin", "middle"].includes(lyric.syllabic) ? "–" : "";
      const text = lyric.text + suffix;
      if (!lyricByText.has(text)) lyricByText.set(text, []);
      lyricByText.get(text).push(voice);
    }

    const lyricParts = [...lyricByText.entries()];
    let lyricText = "";
    if (lyricParts.length === 1) {
      lyricText = lyricParts[0][0];
    } else if (lyricParts.length > 1) {
      lyricText = lyricParts.map(([text, partVoices]) =>
        partVoices.map((voice) => voice === "Bass" ? "Bas" : voice).join("/") + ": " + text
      ).join("   ·   ");
    }

    return {
      measureNumber: measure?.number || "—",
      measureLabel: "Măsura " + (measure?.number || "—"),
      beatLabel,
      lyricText,
      measureProgress: Math.max(0, Math.min(1, measureOffset / measureLength)),
      measureIndex: measure?.index ?? -1
    };
  }

  function applyVoiceFocus() {
    if (!state.osmd || !state.score) return;
    const graphic = osmdGraphicSheet();
    const instruments = state.osmd.Sheet?.Instruments || [];
    const voiceForStaffAndId = new Map();
    const colors = {
      Soprano: "#A63B50",
      Alto: "#7652A1",
      Tenor: "#345F9D",
      Bass: "#28755B"
    };

    for (const [voice, meta] of Object.entries(state.score.voice_metadata || {})) {
      const instrument = instruments[Number(meta.part_index)];
      const staffIndexInPart = Math.max(0, Number(meta.staff || 1) - 1);
      const staff = instrument?.Staves?.[staffIndexInPart];
      const staffIndex = staff?.idInMusicSheet;
      if (Number.isFinite(staffIndex) && meta.voice_id !== undefined) {
        voiceForStaffAndId.set(String(staffIndex) + ":" + String(meta.voice_id), voice);
      }
    }

    const selected = new Set(selectedVoices());
    const muteUnselected = selected.size > 0 && selected.size < Object.keys(colors).length;
    const counts = {};
    for (const measure of (graphic?.MeasureList || []).flat()) {
      if (!measure) continue;
      const staffIndex = measure.ParentStaff?.idInMusicSheet;
      if (!Number.isFinite(staffIndex)) continue;
      for (const staffEntry of measure.staffEntries || []) {
        for (const graphicalVoiceEntry of staffEntry.graphicalVoiceEntries || []) {
          const sourceVoice = graphicalVoiceEntry.parentVoiceEntry?.ParentVoice;
          const voiceId = sourceVoice?.VoiceId;
          const voice = voiceForStaffAndId.get(String(staffIndex) + ":" + String(voiceId));
          if (!voice) continue;
          const color = selected.size === 0
            ? "#24272B"
            : selected.has(voice) ? colors[voice] : (muteUnselected ? "#B8BEC3" : colors[voice]);
          for (const note of graphicalVoiceEntry.notes || []) {
            if (typeof note.setColor !== "function") continue;
            try {
              note.setColor(color, {
                applyToBeams: true,
                applyToFlag: true,
                applyToLyrics: true,
                applyToModifiers: true,
                applyToNoteheads: true,
                applyToStem: true,
                applyToTies: true
              });
              counts[voice] = (counts[voice] || 0) + 1;
            } catch (error) {
              console.warn("Could not color a score note", error);
            }
          }
        }
      }
    }
    state.lastVoiceColorCounts = counts;
    return counts;
  }

  function updateChoirCueUI(cue) {
    const lyric = $("lyric-now");
    const location = $("measure-now");
    if (lyric) {
      lyric.textContent = cue?.lyricText || "Fără versuri în această partitură";
      lyric.classList.toggle("lyric-empty", !cue?.lyricText);
    }
    if (location) {
      location.textContent = [cue?.measureLabel, cue?.beatLabel].filter(Boolean).join("  ·  ");
    }
  }

  function resolvePartVoice(voiceLabel) {
    if (!state.score) return null;
    const partNames = state.score.part_names || {};
    if (Object.prototype.hasOwnProperty.call(partNames, voiceLabel)) return voiceLabel;
    const satbIndex = SATB.indexOf(voiceLabel);
    if (satbIndex < 0) return null;
    const orderedVoice = (state.score.voice_order || Object.keys(partNames))[satbIndex];
    return orderedVoice && Object.prototype.hasOwnProperty.call(partNames, orderedVoice) ? orderedVoice : null;
  }

  function selectedVoices() {
    if (!state.score) return [];
    const checkedLabels = new Set(
      [...document.querySelectorAll(".voice-chip input:checked")].map((input) => input.value)
    );
    const availableVoices = new Set(
      (state.score.notes || [])
        .filter((event) => !event.is_rest && event.pitch !== null)
        .map((event) => event.voice)
    );
    return SATB
      .filter((label) => checkedLabels.has(label))
      .map((label) => resolvePartVoice(label))
      .filter((voice, index, list) => voice && availableVoices.has(voice) && list.indexOf(voice) === index);
  }

  const MIX_STORAGE_PREFIX = "midi-mp4:voice-mix:v2:";

  function voiceVolumeInput(voice) {
    return document.querySelector('[data-voice-volume="' + voice + '"]');
  }

  function voicePanInput(voice) {
    return document.querySelector('[data-voice-pan="' + voice + '"]');
  }

  function voiceLevel(voice) {
    const raw = Number(voiceVolumeInput(voice)?.value ?? 100);
    const safe = Number.isFinite(raw) ? Math.max(0, Math.min(150, raw)) : 100;
    return safe / 100;
  }

  function voicePan(voice) {
    const raw = Number(voicePanInput(voice)?.value ?? 0);
    return Number.isFinite(raw) ? Math.max(-100, Math.min(100, raw)) : 0;
  }

  function currentVoiceLevels() {
    return Object.fromEntries(SATB.map((voice) => [voice, Math.round(voiceLevel(voice) * 100)]));
  }

  function currentVoicePans() {
    return Object.fromEntries(SATB.map((voice) => [voice, Math.round(voicePan(voice))]));
  }

  function panLabel(value) {
    const pan = Math.round(Number(value) || 0);
    if (!pan) return "Centru";
    return (pan < 0 ? "Stânga " : "Dreapta ") + Math.abs(pan);
  }

  function setChannelPan(channel, value, now) {
    const pan = Math.max(-1, Math.min(1, Number(value) / 100));
    if (channel.panner?.pan) {
      channel.panner.pan.cancelScheduledValues(now);
      channel.panner.pan.setTargetAtTime(pan, now, 0.025);
    } else if (channel.panner?.setPosition) {
      const angle = pan * Math.PI / 2;
      channel.panner.setPosition(Math.sin(angle), 0, -Math.cos(angle));
    }
  }

  function persistVoiceMix() {
    if (!state.mixStorageKey) return false;
    const settings = {
      version: 2,
      voices: Object.fromEntries(SATB.map((voice) => [voice, {
        volume: Math.round(voiceLevel(voice) * 100),
        pan: Math.round(voicePan(voice))
      }]))
    };
    try {
      localStorage.setItem(MIX_STORAGE_PREFIX + state.mixStorageKey, JSON.stringify(settings));
      state.mixStorageStatus = "Mix salvat automat pe acest dispozitiv.";
      const status = $("mixer-save-status");
      if (status) status.textContent = state.mixStorageStatus;
      return true;
    } catch (error) {
      state.mixStorageStatus = "Stocarea locală nu este disponibilă; mixul nu poate fi memorat.";
      const status = $("mixer-save-status");
      if (status) status.textContent = state.mixStorageStatus;
      return false;
    }
  }

  function updateVoiceMixer(options = {}) {
    for (const voice of SATB) {
      const volumeInput = voiceVolumeInput(voice);
      const panInput = voicePanInput(voice);
      if (!volumeInput || !panInput) continue;
      const percent = Math.round(voiceLevel(voice) * 100);
      const pan = Math.round(voicePan(voice));
      const volumeOutput = document.querySelector('[data-voice-volume-output="' + voice + '"]');
      const panOutput = document.querySelector('[data-voice-pan-output="' + voice + '"]');
      if (volumeOutput) volumeOutput.textContent = percent + "%";
      if (panOutput) panOutput.textContent = panLabel(pan);
      state.lastAppliedVoiceLevels[voice] = percent;
      state.lastAppliedVoicePans[voice] = pan;

      const channel = state.voiceGainNodes[voice];
      if (channel?.context === state.audioContext && state.audioContext?.state !== "closed") {
        const now = state.audioContext.currentTime;
        channel.node.gain.cancelScheduledValues(now);
        channel.node.gain.setTargetAtTime(percent / 100, now, 0.02);
        setChannelPan(channel, pan, now);
      }
    }
    if (options.persist !== false) persistVoiceMix();
  }

  function setVoiceMixValues(values = {}) {
    for (const voice of SATB) {
      const entry = values?.[voice] || {};
      const volume = Number(entry.volume);
      const pan = Number(entry.pan);
      const volumeInput = voiceVolumeInput(voice);
      const panInput = voicePanInput(voice);
      if (volumeInput) volumeInput.value = String(Number.isFinite(volume) ? Math.max(0, Math.min(150, volume)) : 100);
      if (panInput) panInput.value = String(Number.isFinite(pan) ? Math.max(-100, Math.min(100, pan)) : 0);
    }
    updateVoiceMixer({ persist: false });
  }

  async function scoreMixStorageKey(xmlText) {
    const bytes = new TextEncoder().encode(xmlText);
    if (window.crypto?.subtle?.digest) {
      try {
        const digest = await window.crypto.subtle.digest("SHA-256", bytes);
        return [...new Uint8Array(digest)].map((part) => part.toString(16).padStart(2, "0")).join("");
      } catch (_) {}
    }
    // Deterministic two-lane fallback for browsers where SubtleCrypto is unavailable.
    let first = 0x811c9dc5;
    let second = 0x9e3779b9;
    for (const byte of bytes) {
      first = Math.imul(first ^ byte, 0x01000193) >>> 0;
      second = Math.imul(second ^ byte, 0x85ebca6b) >>> 0;
    }
    return first.toString(16).padStart(8, "0") + second.toString(16).padStart(8, "0");
  }

  function loadVoiceMix(key) {
    state.mixStorageKey = key;
    let values = {};
    let loaded = false;
    try {
      const raw = localStorage.getItem(MIX_STORAGE_PREFIX + key);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (parsed?.version === 2 && parsed.voices && typeof parsed.voices === "object") {
          values = parsed.voices;
          loaded = true;
        }
      }
      state.mixStorageStatus = loaded
        ? "Mixul salvat pentru această partitură a fost restaurat."
        : "Mix nou. Modificările se salvează automat pe acest dispozitiv.";
    } catch (_) {
      state.mixStorageStatus = "Stocarea locală nu este disponibilă; mixul nu poate fi memorat.";
    }
    setVoiceMixValues(values);
    const status = $("mixer-save-status");
    if (status) status.textContent = state.mixStorageStatus;
    return loaded;
  }

  function resetVoiceMixer() {
    setVoiceMixValues({});
    persistVoiceMix();
  }

  function ensureVoiceGainNode(context, voice) {
    const cached = state.voiceGainNodes[voice];
    if (cached?.context === context) return cached.node;
    const node = context.createGain();
    const bus = ensureAudioBus(context);
    const panner = typeof context.createStereoPanner === "function"
      ? context.createStereoPanner()
      : (typeof context.createPanner === "function" ? context.createPanner() : null);
    node.gain.value = voiceLevel(voice);
    if (panner) {
      if ("panningModel" in panner) panner.panningModel = "equalpower";
      node.connect(panner);
      panner.connect(bus.input);
    } else {
      node.connect(bus.input);
    }
    const channel = { context, node, panner };
    state.voiceGainNodes[voice] = channel;
    setChannelPan(channel, voicePan(voice), context.currentTime);
    return node;
  }

  function showError(message) {
    $("error-banner").textContent = message || "A apărut o eroare neașteptată.";
    $("error-banner").hidden = false;
  }

  function clearError() {
    $("error-banner").hidden = true;
    $("error-banner").textContent = "";
  }

  function prepareDisplayXml(xmlText, score) {
    const doc = new DOMParser().parseFromString(xmlText, "application/xml");
    const root = doc.documentElement;
    if (!root || doc.querySelector("parsererror")) return xmlText;
    const parts = [...root.children].filter((node) => node.localName === "part");
    const desiredByPart = new Map();

    for (const [voice, meta] of Object.entries(score.voice_metadata || {})) {
      if (!meta || !Number.isInteger(Number(meta.part_index))) continue;
      const desired = voice === "Soprano" || voice === "Alto" ? "G"
        : voice === "Tenor" || voice === "Bass" ? "F" : "";
      if (!desired) continue;
      const key = Number(meta.part_index) + ":" + String(meta.staff || "1");
      if (!desiredByPart.has(key)) desiredByPart.set(key, new Set());
      desiredByPart.get(key).add(desired);
    }

    for (let partIndex = 0; partIndex < parts.length; partIndex++) {
      const part = parts[partIndex];
      const staffTargets = new Map();
      for (const [key, signs] of desiredByPart.entries()) {
        const [partText, staffText] = key.split(":");
        if (Number(partText) !== partIndex || signs.size !== 1) continue;
        staffTargets.set(staffText, [...signs][0]);
      }
      if (!staffTargets.size) continue;
      const measures = [...part.children].filter((node) => node.localName === "measure");
      for (let measureIndex = 0; measureIndex < measures.length; measureIndex++) {
        const measure = measures[measureIndex];
        let attributes = [...measure.children].find((node) => node.localName === "attributes");
        if (!attributes && measureIndex === 0) {
          attributes = doc.createElement("attributes");
          measure.insertBefore(attributes, measure.firstChild);
        }
        if (!attributes) continue;
        for (const [staffNumber, sign] of staffTargets.entries()) {
          let clef = [...attributes.children].find((node) =>
            node.localName === "clef" && String(node.getAttribute("number") || "1") === staffNumber
          );
          if (!clef && measureIndex === 0) {
            clef = doc.createElement("clef");
            if (staffNumber !== "1") clef.setAttribute("number", staffNumber);
            attributes.appendChild(clef);
          }
          if (!clef) continue;
          let signNode = [...clef.children].find((node) => node.localName === "sign");
          if (!signNode) {
            signNode = doc.createElement("sign");
            clef.appendChild(signNode);
          }
          signNode.textContent = sign;
          let lineNode = [...clef.children].find((node) => node.localName === "line");
          if (!lineNode) {
            lineNode = doc.createElement("line");
            clef.appendChild(lineNode);
          }
          lineNode.textContent = sign === "G" ? "2" : "4";
        }
      }
    }
    return new XMLSerializer().serializeToString(doc);
  }

  async function renderScore(xmlText) {
    if (!window.opensheetmusicdisplay?.OpenSheetMusicDisplay) {
      throw new Error("Lipsește rendererul de partituri OSMD. Reîncarcă pagina după ce build-ul s-a terminat.");
    }
    const target = $("score-render");
    target.innerHTML = "";
    const osmd = new window.opensheetmusicdisplay.OpenSheetMusicDisplay(target, {
      autoResize: true,
      backend: "svg",
      drawTitle: true,
      drawComposer: true,
      drawPartNames: true,
      followCursor: true,
      pageFormat: "Endless",
      drawingParameters: "compacttight",
      newSystemFromXML: true
    });
    const displayXml = prepareDisplayXml(xmlText, state.score);
    await osmd.load(displayXml, state.score.title);
    osmd.render();
    state.osmd = osmd;
    applyVoiceFocus();
    state.lastCursorQ = 0;
    try {
      if (osmd.cursor) {
        osmd.cursor.CursorOptions = { type: 1, color: "#ef5b70", alpha: 0.96, follow: true };
        osmd.cursor.reset();
        osmd.cursor.show();
        osmd.cursor.update();
      }
    } catch (error) {
      console.warn("OSMD cursor could not be initialized", error);
    }
  }

  function showAnalysis(score) {
    $("note-count").textContent = score.note_count.toLocaleString("ro-RO");
    $("tempo-count").textContent = String(score.tempos.length);
    $("voice-count").textContent = String(score.voices_found.length);
    updateDurationLabel();
    const counts = {};
    for (const event of score.notes) if (!event.is_rest && event.pitch !== null) counts[event.voice] = (counts[event.voice] || 0) + 1;
    const panel = $("voice-analysis");
    panel.innerHTML = "";
    for (const voice of SATB) {
      if (!Object.prototype.hasOwnProperty.call(score.part_names, voice)) continue;
      const row = document.createElement("div");
      row.className = "part-item";
      const label = document.createElement("span");
      label.textContent = voice;
      const detail = document.createElement("span");
      const clef = score.voice_metadata?.[voice]?.clef_sign;
      const clefLabel = clef === "G" ? " · cheia Sol" : clef === "F" ? " · cheia Fa" : "";
      detail.textContent = score.part_names[voice] + clefLabel + " · " + (counts[voice] || 0) + " note";
      row.append(label, detail);
      panel.append(row);
    }
    for (const voice of Object.keys(score.part_names)) {
      if (SATB.includes(voice)) continue;
      const row = document.createElement("div");
      row.className = "part-item";
      row.textContent = voice + " · " + (counts[voice] || 0) + " note";
      panel.append(row);
    }
    document.querySelectorAll("[data-midi-voice]").forEach((button) => {
      const voice = button.dataset.midiVoice;
      button.disabled = voice !== "all" && !resolvePartVoice(voice);
    });
  }

  function updateDurationLabel() {
    if (!state.score) return;
    const referenceBpm = Number($("tempo").value);
    const duration = secondsAtQuarter(state.score.total_quarters, scaleTempos(state.score.tempos, referenceBpm));
    $("duration").textContent = formatTime(duration);
  }

  async function importFile(file) {
    if (!file) return;
    clearError();
    stopPlayback();
    $("upload-status").textContent = "Citesc și analizez local: " + file.name;
    $("browse").disabled = true;
    try {
      if (file.size > 50 * 1024 * 1024) throw new Error("Fișierul depășește limita de 50 MB.");
      const xmlText = await getXmlFromFile(file);
      if (!xmlText.trim()) throw new Error("Fișierul MusicXML este gol.");
      const score = parseXml(xmlText, file.name);
      if (!score.notes.some((event) => !event.is_rest && event.pitch !== null)) throw new Error("Nu am găsit note muzicale în partitură.");
      if (score.total_quarters <= 0) throw new Error("Durata partiturii nu a putut fi determinată.");
      const mixKey = await scoreMixStorageKey(xmlText);
      state.score = score;
      loadVoiceMix(mixKey);
      state.sourceXml = xmlText;
      state.sourceName = file.name;
      state.sourceType = file.name.toLowerCase().endsWith(".mxl") ? "application/vnd.recordare.musicxml" : "application/vnd.recordare.musicxml+xml";
      $("score-panel").hidden = false;
      await renderScore(xmlText);
      $("score-title").textContent = score.title;
      $("score-meta").textContent = file.name + " · " + score.note_count + " note detectate · " + score.voice_order.length + " părți";
      $("preview-button").disabled = false;
      $("download-midi").disabled = false;
      $("export-video").disabled = false;
      $("video-status").textContent = "Gata pentru export. Formatul MP4/WebM se alege automat după capabilitățile browserului.";
      showAnalysis(score);
      updateChoirCueUI(choirCueAtQuarter(0));
      $("upload-status").textContent = "Import reușit: " + file.name + " · procesat local";
      $("cursor-label").textContent = "Cursor: pregătit";
      $("runtime-status").textContent = "Partitură încărcată local";
    } catch (error) {
      state.score = null;
      state.mixStorageKey = null;
      setVoiceMixValues({});
      $("score-panel").hidden = true;
      showError(error.message || String(error));
      $("upload-status").textContent = "Importul nu a reușit.";
    } finally {
      $("browse").disabled = false;
    }
  }

  function createMidi(voice = "all") {
    if (!state.score) throw new Error("Importă mai întâi o partitură.");
    const selected = voice === "all" ? Object.keys(state.score.part_names) : [resolvePartVoice(voice)];
    if (!selected.every((name) => name && Object.prototype.hasOwnProperty.call(state.score.part_names, name))) {
      throw new Error("Vocea selectată nu există în partitură.");
    }
    const bpm = Number($("tempo").value);
    const tempos = scaleTempos(state.score.tempos, bpm);
    const midi = new Midi();
    midi.name = state.score.title;
    midi.header.tempos.splice(0, midi.header.tempos.length);
    for (const item of tempos) {
      midi.header.tempos.push({ ticks: Math.max(0, Math.round(item.start_q * midi.header.ppq)), bpm: item.bpm });
    }
    midi.header.update();
    const collapsed = collapseTies(state.score.notes);
    selected.forEach((voiceName) => {
      const track = midi.addTrack();
      track.name = voiceName;
      for (const event of collapsed) {
        if (event.voice !== voiceName || event.pitch === null) continue;
        const start = secondsAtQuarter(event.start_q, tempos);
        const end = secondsAtQuarter(event.start_q + event.duration_q, tempos);
        track.addNote({
          midi: event.pitch,
          time: start,
          duration: Math.max(0.01, end - start),
          velocity: 0.82
        });
      }
    });
    return midi.toArray();
  }

  function downloadMidi(voice = "all") {
    try {
      const bytes = createMidi(voice);
      const blob = new Blob([bytes], { type: "audio/midi" });
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      const safeTitle = (state.score.title || "score").replace(/[^a-z0-9_-]+/gi, "-").replace(/^-|-$/g, "").slice(0, 60) || "score";
      anchor.href = url;
      anchor.download = safeTitle + "-" + (voice === "all" ? "SATB" : voice) + ".mid";
      document.body.append(anchor);
      anchor.click();
      anchor.remove();
      setTimeout(() => URL.revokeObjectURL(url), 30000);
    } catch (error) {
      showError(error.message || String(error));
    }
  }

  function stopPlayback() {
    cancelAnimationFrame(state.animationFrame);
    state.animationFrame = 0;
    for (const node of state.activeNodes) {
      try { node.stop(); } catch (_) {}
      try { node.disconnect(); } catch (_) {}
    }
    state.activeNodes = [];
    $("pause-button").disabled = true;
    $("playback-progress").value = 0;
    $("playback-time").textContent = "00:00 / " + formatTime(state.playbackDuration);
    $("cursor-label").textContent = "Cursor: oprit";
    updateChoirCueUI(choirCueAtQuarter(0));
  }

  function ensureAudioBus(context) {
    if (state.audioBus && state.audioBus.context === context) return state.audioBus;
    const input = context.createGain();
    const analyser = context.createAnalyser();
    const compressor = context.createDynamicsCompressor();
    input.gain.value = 0.92;
    analyser.fftSize = 2048;
    analyser.smoothingTimeConstant = 0.12;
    compressor.threshold.value = -18;
    compressor.knee.value = 18;
    compressor.ratio.value = 4;
    compressor.attack.value = 0.004;
    compressor.release.value = 0.16;
    input.connect(analyser);
    analyser.connect(compressor);
    compressor.connect(context.destination);
    state.audioBus = { context, input, analyser, compressor };
    return state.audioBus;
  }

  function audioRms() {
    const analyser = state.audioBus?.analyser;
    if (!analyser) return 0;
    const samples = new Float32Array(analyser.fftSize);
    analyser.getFloatTimeDomainData(samples);
    let sum = 0;
    for (const sample of samples) sum += sample * sample;
    return Math.sqrt(sum / samples.length);
  }

  async function ensureAudioContext() {
    const AudioContextClass = window.AudioContext || window.webkitAudioContext;
    if (!AudioContextClass) throw new Error("Acest browser nu oferă Web Audio API.");
    if (!state.audioContext || state.audioContext.state === "closed") {
      state.audioContext = new AudioContextClass();
      state.audioBus = null;
      state.voiceGainNodes = {};
    }
    if (state.audioContext.state !== "running") {
      await state.audioContext.resume();
    }
    if (state.audioContext.state !== "running") {
      throw new Error("Motorul audio nu a pornit. Verifică ieșirea audio și permisiunile browserului, apoi apasă din nou Preview.");
    }
    return { context: state.audioContext, bus: ensureAudioBus(state.audioContext) };
  }

  function scheduleTone(context, midiPitch, startAt, endAt, velocity, voice) {
    if (!Number.isFinite(midiPitch) || endAt <= startAt) return;
    const bus = ensureAudioBus(context);
    const output = voice ? ensureVoiceGainNode(context, voice) : bus.input;
    if (voice) state.lastScheduledVoiceCounts[voice] = (state.lastScheduledVoiceCounts[voice] || 0) + 1;
    const frequency = 440 * Math.pow(2, (midiPitch - 69) / 12);
    // Audible even through laptop speakers; the shared compressor controls chords.
    const partials = [{ ratio: 1, level: 0.24 }, { ratio: 2, level: 0.065 }, { ratio: 3, level: 0.022 }];
    for (const partial of partials) {
      const oscillator = context.createOscillator();
      const gain = context.createGain();
      oscillator.type = "sine";
      oscillator.frequency.value = frequency * partial.ratio;
      const onset = Math.max(context.currentTime + 0.008, startAt);
      const finish = Math.max(onset + 0.055, endAt);
      const peak = partial.level * Math.min(1, Math.max(0.25, velocity));
      const attackEnd = onset + Math.min(0.025, (finish - onset) / 3);
      const releaseStart = Math.max(attackEnd + 0.005, finish - 0.055);
      gain.gain.cancelScheduledValues(context.currentTime);
      gain.gain.setValueAtTime(0.0001, onset);
      gain.gain.exponentialRampToValueAtTime(Math.max(0.0002, peak), attackEnd);
      gain.gain.setValueAtTime(Math.max(0.0002, peak), releaseStart);
      gain.gain.exponentialRampToValueAtTime(0.0001, finish);
      oscillator.connect(gain);
      gain.connect(output);
      oscillator.start(onset);
      oscillator.stop(finish + 0.02);
      state.activeNodes.push(oscillator, gain);
    }
  }

  function scheduleMetronomeClick(context, startAt, accented) {
    const bus = ensureAudioBus(context);
    const oscillator = context.createOscillator();
    const gain = context.createGain();
    const onset = Math.max(context.currentTime + 0.008, startAt);
    const peak = accented ? 0.17 : 0.095;
    const finish = onset + (accented ? 0.085 : 0.06);
    oscillator.type = "sine";
    oscillator.frequency.setValueAtTime(accented ? 1480 : 1050, onset);
    gain.gain.setValueAtTime(0.0001, onset);
    gain.gain.exponentialRampToValueAtTime(peak, onset + 0.006);
    gain.gain.exponentialRampToValueAtTime(0.0001, finish);
    oscillator.connect(gain);
    gain.connect(bus.input);
    oscillator.start(onset);
    oscillator.stop(finish + 0.01);
    state.activeNodes.push(oscillator, gain);
  }

  function scheduleMetronome(context, origin, tempos) {
    state.lastMetronomeTicks = 0;
    if (!$("metronome-enabled")?.checked || !state.score) return 0;
    const measures = state.score.measures || [];
    const sequence = measures.length ? measures : [{
      start_q: 0,
      end_q: state.score.total_quarters,
      numerator: 4,
      denominator: 4
    }];
    let ticks = 0;
    for (const measure of sequence) {
      const start = Number(measure.start_q) || 0;
      const end = Number(measure.end_q) || start;
      const numerator = Math.max(1, Number(measure.numerator) || 4);
      const denominator = Math.max(1, Number(measure.denominator) || 4);
      const beatLength = denominator === 8 && numerator >= 6 && numerator % 3 === 0
        ? 3 * 4 / denominator
        : 4 / denominator;
      if (!(beatLength > 0) || !(end > start)) continue;
      for (let q = start, beat = 0; q < end - 1e-4; q += beatLength, beat++) {
        const at = origin + secondsAtQuarter(q, tempos);
        scheduleMetronomeClick(context, at, beat === 0);
        ticks++;
      }
    }
    state.lastMetronomeTicks = ticks;
    return ticks;
  }

  async function playPreview() {
    if (!state.score) return;
    const voices = selectedVoices();
    if (!voices.length) {
      showError("Selectează cel puțin o voce pentru preview.");
      return;
    }
    clearError();
    stopPlayback();
    let context;
    try {
      const audio = await ensureAudioContext();
      context = audio.context;
    } catch (error) {
      showError(error.message || String(error));
      $("piano-status").textContent = "Audio indisponibil: " + (error.message || String(error));
      return;
    }
    const tempos = scaleTempos(state.score.tempos, Number($("tempo").value));
    const total = secondsAtQuarter(state.score.total_quarters, tempos);
    const offsetSeconds = Number($("offset").value) / 1000;
    if (total > 1200) {
      showError("Preview-ul browser este limitat la 20 de minute pentru a evita consumul excesiv de memorie.");
      return;
    }
    const origin = context.currentTime + 0.12;
    const selectedEvents = collapseTies(state.score.notes).filter((event) => voices.includes(event.voice));
    if (!selectedEvents.length) {
      showError("Vocile selectate nu conțin note MIDI valide.");
      $("piano-status").textContent = "Nu există note pentru preview.";
      return;
    }
    if (selectedEvents.length > 50000) {
      showError("Partitura are prea multe evenimente pentru preview-ul browser în această versiune.");
      return;
    }
    state.lastScheduledVoiceCounts = {};
    for (const event of selectedEvents) {
      const start = origin + secondsAtQuarter(event.start_q, tempos);
      const end = origin + secondsAtQuarter(event.start_q + event.duration_q, tempos);
      scheduleTone(context, event.pitch, start, Math.max(start + 0.04, end), 0.82, event.voice);
    }
    const metronomeTicks = scheduleMetronome(context, origin, tempos);

    state.playbackStart = origin;
    state.playbackDuration = total;
    state.lastCursorQ = 0;
    try {
      state.osmd?.cursor?.reset?.();
      state.osmd?.cursor?.show?.();
      state.osmd?.cursor?.update?.();
    } catch (_) {}
    $("pause-button").disabled = false;
    $("cursor-label").textContent = "Cursor: redare";
    const update = () => {
      const elapsed = Math.max(0, context.currentTime - state.playbackStart);
      const musicSeconds = Math.max(0, elapsed - offsetSeconds);
      const q = quartersAtSeconds(musicSeconds, tempos);
      syncCursor(q);
      updateChoirCueUI(choirCueAtQuarter(q, voices));
      const progress = total ? Math.min(100, 100 * elapsed / total) : 100;
      $("playback-progress").value = progress;
      $("playback-time").textContent = formatTime(elapsed) + " / " + formatTime(total);
      if (elapsed >= total + 0.12) {
        state.animationFrame = 0;
        for (const node of state.activeNodes) {
          try { node.disconnect(); } catch (_) {}
        }
        state.activeNodes = [];
        $("pause-button").disabled = true;
        $("playback-progress").value = 100;
        $("cursor-label").textContent = "Cursor: final";
        $("piano-status").textContent = "Preview încheiat.";
        updateChoirCueUI(choirCueAtQuarter(total, voices));
        return;
      }
      state.animationFrame = requestAnimationFrame(update);
    };
    state.animationFrame = requestAnimationFrame(update);
    $("piano-status").textContent = "Audio activ · " + selectedEvents.length + " note · " + voices.join(", ")
      + (metronomeTicks ? " · metronom " + metronomeTicks + " bătăi" : "");
  }


  function osmdGraphicSheet() {
    return state.osmd?.GraphicSheet || state.osmd?.graphic || null;
  }

  function svgElementForMeasure(measure) {
    try {
      const element = measure?.getSVGGElement?.() || measure?.svgGElement;
      if (element?.ownerSVGElement) return element;
      const id = measure?.getSVGGElementId?.();
      if (id) {
        const found = $("score-render").querySelector("#" + CSS.escape(id));
        if (found?.ownerSVGElement) return found;
      }
    } catch (error) {
      console.warn("Could not access a rendered measure group", error);
    }
    return null;
  }

  async function makeSvgImage(svg) {
    const bounds = svg.getBoundingClientRect();
    if (bounds.width < 100 || bounds.height < 50) {
      throw new Error("O pagină a partiturii nu are dimensiuni valide pentru video.");
    }
    const clone = svg.cloneNode(true);
    clone.setAttribute("xmlns", "http://www.w3.org/2000/svg");
    const pixelWidth = Math.max(1, Math.ceil(bounds.width * 2));
    const pixelHeight = Math.max(1, Math.ceil(bounds.height * 2));
    const viewBox = clone.getAttribute("viewBox");
    clone.setAttribute("width", String(pixelWidth));
    clone.setAttribute("height", String(pixelHeight));
    if (!viewBox) clone.setAttribute("viewBox", "0 0 " + pixelWidth + " " + pixelHeight);
    const source = new XMLSerializer().serializeToString(clone);
    const url = URL.createObjectURL(new Blob([source], { type: "image/svg+xml;charset=utf-8" }));
    const image = new Image();
    try {
      await new Promise((resolve, reject) => {
        image.onload = resolve;
        image.onerror = () => reject(new Error("Nu am putut rasteriza pagina partiturii pentru video."));
        image.src = url;
      });
      return { image, url, svg, bounds };
    } catch (error) {
      URL.revokeObjectURL(url);
      throw error;
    }
  }

  async function makeSystemShots() {
    const graphic = osmdGraphicSheet();
    if (!graphic) throw new Error("OpenSheetMusicDisplay nu a expus structura grafică a partiturii.");
    let systems = (graphic.MusicPages || []).flatMap((page) => page.MusicSystems || []);
    if (!systems.length) {
      const seen = new Set();
      systems = (graphic.MeasureList || []).flatMap((row) => row || [])
        .map((measure) => measure?.ParentMusicSystem)
        .filter((system) => {
          const id = system?.Id ?? system?.id;
          if (!system || seen.has(id)) return false;
          seen.add(id);
          return true;
        });
    }
    if (!systems.length) throw new Error("Nu am putut identifica sistemele muzicale din partitură.");

    const imageCache = new Map();
    const shots = [];
    for (let index = 0; index < systems.length; index++) {
      const system = systems[index];
      const systemId = system.Id ?? system.id ?? index;
      const measures = (system.GraphicalMeasures || []).flat().filter(Boolean);
      const graphicMeasures = measures.length
        ? measures
        : (graphic.MeasureList || []).flat().filter((measure) =>
            measure?.ParentMusicSystem && (measure.ParentMusicSystem.Id ?? measure.ParentMusicSystem.id) === systemId
          );
      const entries = graphicMeasures
        .map((measure) => ({ measure, element: svgElementForMeasure(measure) }))
        .filter((entry) => entry.element?.ownerSVGElement);
      if (!entries.length) continue;

      const svg = entries[0].element.ownerSVGElement;
      const svgRect = svg.getBoundingClientRect();
      const samePageEntries = entries.filter((entry) => entry.element.ownerSVGElement === svg);
      const rectangles = samePageEntries.map((entry) => entry.element.getBoundingClientRect())
        .filter((rect) => rect.width > 0 && rect.height > 0);
      if (!rectangles.length) continue;

      // A system is the complete horizontal line of music across every staff.
      // Crop bounds come from OSMD's actual measure groups, not from scroll or
      // cursor screen coordinates. That prevents the score image and cursor
      // from drifting apart when the viewport moves to another system.
      const left = Math.min(...rectangles.map((rect) => rect.left)) - svgRect.left;
      const top = Math.min(...rectangles.map((rect) => rect.top)) - svgRect.top;
      const right = Math.max(...rectangles.map((rect) => rect.right)) - svgRect.left;
      const bottom = Math.max(...rectangles.map((rect) => rect.bottom)) - svgRect.top;
      const padding = { left: 18, top: 16, right: 20, bottom: 20 };
      const crop = {
        left: Math.max(0, left - padding.left),
        top: Math.max(0, top - padding.top),
        width: Math.min(svgRect.width, right + padding.right) - Math.max(0, left - padding.left),
        height: Math.min(svgRect.height, bottom + padding.bottom) - Math.max(0, top - padding.top)
      };
      if (!(crop.width > 100 && crop.height > 40)) continue;

      const measureNumbers = samePageEntries.map((entry) => Number(entry.measure.MeasureNumber))
        .filter((number) => Number.isFinite(number) && number > 0);
      const imageKey = svg;
      if (!imageCache.has(imageKey)) imageCache.set(imageKey, makeSvgImage(svg));
      shots.push({
        id: systemId,
        system,
        index: shots.length,
        svg,
        svgRect,
        crop,
        measureStart: measureNumbers.length ? Math.min(...measureNumbers) : null,
        measureEnd: measureNumbers.length ? Math.max(...measureNumbers) : null,
        imagePromise: imageCache.get(imageKey)
      });
    }
    if (!shots.length) {
      throw new Error("Nu am găsit grupurile SVG ale sistemelor. Verifică dacă browserul a încărcat rendererul OSMD.");
    }
    for (const shot of shots) {
      shot.snapshot = await shot.imagePromise;
      shot.image = shot.snapshot.image;
      shot.svgRect = shot.snapshot.bounds;
      shot.scaleX = shot.image.naturalWidth / shot.svgRect.width;
      shot.scaleY = shot.image.naturalHeight / shot.svgRect.height;
      shot.sourceCrop = {
        x: shot.crop.left * shot.scaleX,
        y: shot.crop.top * shot.scaleY,
        width: shot.crop.width * shot.scaleX,
        height: shot.crop.height * shot.scaleY
      };
    }
    return shots;
  }

  function currentSystemShot(shots) {
    const graphic = osmdGraphicSheet();
    const cursor = state.osmd?.cursor;
    const iterator = cursor?.iterator || cursor?.Iterator;
    const measureIndex = iterator?.CurrentMeasureIndex ?? iterator?.currentMeasureIndex;
    if (Number.isFinite(measureIndex)) {
      const measureRow = graphic?.MeasureList?.[measureIndex] || [];
      const measure = measureRow.find((item) => item?.ParentMusicSystem);
      const currentSystemId = measure?.ParentMusicSystem?.Id ?? measure?.ParentMusicSystem?.id;
      if (currentSystemId !== undefined) {
        const match = shots.find((shot) => shot.id === currentSystemId);
        if (match) return match;
      }
    }
    const pageNumber = cursor?.currentPageNumber;
    if (Number.isFinite(pageNumber)) {
      const pageSystems = (graphic?.MusicPages || []).find((page) => page.PageNumber === pageNumber)?.MusicSystems || [];
      const firstPageSystemId = pageSystems[0]?.Id ?? pageSystems[0]?.id;
      const match = shots.find((shot) => shot.id === firstPageSystemId);
      if (match) return match;
    }
    return shots[0];
  }

  function cursorXWithinShot(shot) {
    const cursor = state.osmd?.cursor;
    const noteElements = (cursor?.GNotesUnderCursor?.() || [])
      .map((note) => {
        try { return note.getSVGGElement?.() || (note.getSVGId?.() ? $("score-render").querySelector("#" + CSS.escape(note.getSVGId())) : null); }
        catch (_) { return null; }
      })
      .filter((element) => element?.ownerSVGElement === shot.svg);
    const centers = noteElements.map((element) => {
      const rect = element.getBoundingClientRect();
      return rect.left + rect.width / 2 - shot.svgRect.left;
    }).filter((value) => Number.isFinite(value));
    if (centers.length) {
      centers.sort((a, b) => a - b);
      return centers[Math.floor(centers.length / 2)];
    }
    const cursorElement = cursor?.cursorElement;
    if (cursorElement && cursorElement.style.display !== "none") {
      const rect = cursorElement.getBoundingClientRect();
      if (rect.width > 0) return rect.left + rect.width / 2 - shot.svgRect.left;
    }
    return shot.crop.left + 20;
  }

  function drawChoirSystem(ctx, shot, cursorX, alpha, scoreTitle, totalSystems, selectedVoices, cue) {
    const canvasWidth = ctx.canvas.width;
    const canvasHeight = ctx.canvas.height;
    const headerHeight = 128;
    const footerHeight = 166;
    const stage = {
      x: 86,
      y: headerHeight + 28,
      width: canvasWidth - 172,
      height: canvasHeight - headerHeight - footerHeight - 52
    };
    const source = shot.sourceCrop;
    const fitScale = Math.min(stage.width / source.width, stage.height / source.height);
    const drawWidth = source.width * fitScale;
    const drawHeight = source.height * fitScale;
    const drawX = (canvasWidth - drawWidth) / 2;
    const drawY = stage.y + (stage.height - drawHeight) / 2;
    const sourceCursorX = cursorX * shot.scaleX;
    const outputCursorX = drawX + (sourceCursorX - source.x) * fitScale;

    ctx.save();
    ctx.globalAlpha = alpha;
    ctx.fillStyle = "#F5F1E8";
    ctx.fillRect(0, 0, canvasWidth, canvasHeight);

    // Calm, high-contrast header: system and current measure/beat are the
    // information a singer needs first. The score title stays secondary.
    ctx.fillStyle = "#16232B";
    ctx.fillRect(0, 0, canvasWidth, headerHeight);
    ctx.fillStyle = "#A6E7C3";
    ctx.font = "700 18px -apple-system, BlinkMacSystemFont, sans-serif";
    ctx.fillText("MIDI–MP4  /  COR SATB", 86, 34);
    ctx.fillStyle = "#FFFFFF";
    ctx.font = "700 29px -apple-system, BlinkMacSystemFont, sans-serif";
    let title = String(scoreTitle || "Partitură SATB");
    const titleMaxWidth = 980;
    while (title.length > 4 && ctx.measureText(title).width > titleMaxWidth) {
      title = title.slice(0, -2).trimEnd() + "…";
    }
    ctx.fillText(title, 86, 82);

    ctx.textAlign = "right";
    ctx.fillStyle = "#FFFFFF";
    ctx.font = "700 24px -apple-system, BlinkMacSystemFont, sans-serif";
    ctx.fillText("SISTEM " + (shot.index + 1) + " / " + totalSystems, canvasWidth - 86, 50);
    ctx.fillStyle = "#A6E7C3";
    ctx.font = "700 19px -apple-system, BlinkMacSystemFont, sans-serif";
    const fallbackMeasure = shot.measureStart !== null
      ? (shot.measureStart === shot.measureEnd ? "MĂSURA " + shot.measureStart : "MĂSURI " + shot.measureStart + "–" + shot.measureEnd)
      : "PARTITURĂ SINCRONIZATĂ";
    const currentPosition = [cue?.measureLabel, cue?.beatLabel].filter(Boolean).join("  ·  ");
    ctx.fillText(currentPosition || fallbackMeasure, canvasWidth - 86, 88);
    ctx.textAlign = "left";

    // Complete score system: all staves, lyrics, clefs and barlines stay together.
    ctx.fillStyle = "#FFFFFF";
    ctx.fillRect(drawX - 18, drawY - 16, drawWidth + 36, drawHeight + 32);
    ctx.drawImage(
      shot.image,
      source.x, source.y, source.width, source.height,
      drawX, drawY, drawWidth, drawHeight
    );

    // A soft reading band plus a high-contrast cursor line.
    const cursorInRange = outputCursorX >= drawX - 2 && outputCursorX <= drawX + drawWidth + 2;
    if (cursorInRange) {
      ctx.fillStyle = "rgba(224, 67, 82, 0.13)";
      ctx.fillRect(outputCursorX - 12, drawY - 12, 24, drawHeight + 24);
      ctx.strokeStyle = "#D7354A";
      ctx.lineWidth = 5;
      ctx.shadowColor = "rgba(120, 25, 38, 0.24)";
      ctx.shadowBlur = 7;
      ctx.beginPath();
      ctx.moveTo(outputCursorX, drawY - 16);
      ctx.lineTo(outputCursorX, drawY + drawHeight + 16);
      ctx.stroke();
      ctx.shadowBlur = 0;
      ctx.fillStyle = "#D7354A";
      ctx.beginPath();
      ctx.moveTo(outputCursorX - 11, drawY - 22);
      ctx.lineTo(outputCursorX + 11, drawY - 22);
      ctx.lineTo(outputCursorX, drawY - 7);
      ctx.closePath();
      ctx.fill();
    }

    // Choir footer: voice legend, current syllable/word and measure progress.
    const footerY = canvasHeight - footerHeight;
    ctx.fillStyle = "#E8E3D9";
    ctx.fillRect(0, footerY, canvasWidth, footerHeight);
    const voiceNames = [
      ["SOPRANO", "#A63B50"],
      ["ALTO", "#7652A1"],
      ["TENOR", "#345F9D"],
      ["BAS", "#28755B"]
    ].filter(([name]) => selectedVoices.some((voice) =>
      voice.toLowerCase() === name.toLowerCase() || (name === "BAS" && voice === "Bass")
    ));

    ctx.font = "700 16px -apple-system, BlinkMacSystemFont, sans-serif";
    let x = 86;
    for (const [name, color] of voiceNames) {
      ctx.fillStyle = color;
      ctx.beginPath();
      ctx.arc(x + 7, footerY + 27, 7, 0, Math.PI * 2);
      ctx.fill();
      ctx.fillStyle = "#26333A";
      ctx.fillText(name, x + 24, footerY + 33);
      x += 186;
    }

    const lyricText = cue?.lyricText || "Urmărește partitura și cursorul roșu";
    ctx.fillStyle = cue?.lyricText ? "#172A35" : "#6F7A80";
    ctx.textAlign = "center";
    ctx.font = cue?.lyricText
      ? "700 38px -apple-system, BlinkMacSystemFont, sans-serif"
      : "600 24px -apple-system, BlinkMacSystemFont, sans-serif";
    const lyricMaxWidth = canvasWidth - 220;
    let visibleLyric = lyricText;
    while (visibleLyric.length > 4 && ctx.measureText(visibleLyric).width > lyricMaxWidth) {
      visibleLyric = visibleLyric.slice(0, -2).trimEnd() + "…";
    }
    ctx.fillText(visibleLyric, canvasWidth / 2, footerY + 91);

    const progressLeft = 86;
    const progressTop = footerY + 127;
    const progressWidth = canvasWidth - 172;
    ctx.fillStyle = "#C8CFCB";
    ctx.fillRect(progressLeft, progressTop, progressWidth, 8);
    ctx.fillStyle = "#2D8060";
    ctx.fillRect(progressLeft, progressTop, progressWidth * Math.max(0, Math.min(1, cue?.measureProgress || 0)), 8);
    ctx.textAlign = "right";
    ctx.fillStyle = "#66747A";
    ctx.font = "500 12px -apple-system, BlinkMacSystemFont, sans-serif";
    ctx.fillText("Progresul măsurii", canvasWidth - 86, footerY + 153);
    ctx.textAlign = "left";
    ctx.restore();
  }

  function downloadVideoBlob(blob, title) {
    const mime = blob.type || state.videoRecorder?.mimeType || "video/webm";
    const extension = mime.includes("mp4") ? "mp4" : "webm";
    const safeTitle = (title || "midi-mp4").replace(/[^a-z0-9_-]+/gi, "-").replace(/^-|-$/g, "").slice(0, 60) || "midi-mp4";
    const url = URL.createObjectURL(blob);
    const link = $("video-download");
    if (state.videoUrl) URL.revokeObjectURL(state.videoUrl);
    state.videoUrl = url;
    link.href = url;
    link.download = safeTitle + "-SATB." + extension;
    link.hidden = false;
    link.textContent = "↓ Descarcă video (" + extension.toUpperCase() + ")";
    const preview = $("video-preview");
    preview.src = url;
    preview.hidden = false;
    preview.load();
  }
  async function exportScoreVideo() {
    if (!state.score || !state.osmd) return;
    if (state.videoRecording) return;
    clearError();
    const voices = selectedVoices();
    if (!voices.length) {
      showError("Selectează cel puțin o voce înainte de exportul video.");
      return;
    }
    if (typeof MediaRecorder === "undefined" || !HTMLCanvasElement.prototype.captureStream) {
      showError("Acest browser nu oferă MediaRecorder/canvas.captureStream pentru export video.");
      return;
    }

    const button = $("export-video");
    const status = $("video-status");
    const progress = $("video-progress");
    button.disabled = true;
    $("preview-button").disabled = true;
    $("new-score").disabled = true;
    $("browse").disabled = true;
    button.textContent = "Pregătesc sistemele…";
    $("video-download").hidden = true;
    $("video-preview").hidden = true;
    progress.value = 0;
    state.videoRecording = true;
    state.videoSystemTrace = [];
    let canvasStream = null;
    let recorder = null;
    let audioDestination = null;
    let previousFollowCursor;
    let followCursorChanged = false;

    try {
      const audio = await ensureAudioContext();
      const context = audio.context;
      const bus = audio.bus;
      const tempos = scaleTempos(state.score.tempos, Number($("tempo").value));
      const total = secondsAtQuarter(state.score.total_quarters, tempos);
      const offsetSeconds = Number($("offset").value) / 1000;
      if (!(total > 0)) throw new Error("Nu am putut calcula durata partiturii pentru export video.");
      if (total > 900) throw new Error("Exportul video din browser este limitat la 15 minute.");
      const selectedEvents = collapseTies(state.score.notes).filter((event) => voices.includes(event.voice));
      if (!selectedEvents.length) throw new Error("Nu există note pentru vocile selectate.");
      if (selectedEvents.length > 50000) throw new Error("Partitura are prea multe note pentru export video în browser.");

      status.textContent = "Identific sistemele și portativele pentru afișare…";
      const shots = await makeSystemShots();
      if (!shots.length) throw new Error("Partitura nu conține sisteme care pot fi filmate.");
      if (shots.length > 1) {
        status.textContent = "Am găsit " + shots.length + " sisteme. Pregătesc urmărirea rând cu rând…";
      } else {
        status.textContent = "Am găsit un sistem. Pregătesc înregistrarea…";
      }

      const canvas = document.createElement("canvas");
      canvas.width = 1920;
      canvas.height = 1080;
      const ctx = canvas.getContext("2d", { alpha: false });
      if (!ctx) throw new Error("Nu am putut crea suprafața video.");

      // Auto-scroll is useful in the live preview, but would move the SVG viewport
      // underneath the video crop. Freeze it while recording; the video follows
      // OSMD's current system directly from its graphical measure model.
      previousFollowCursor = state.osmd.FollowCursor;
      state.osmd.FollowCursor = false;
      followCursorChanged = true;

      canvasStream = canvas.captureStream(30);
      audioDestination = context.createMediaStreamDestination();
      bus.compressor.connect(audioDestination);
      state.captureDestination = audioDestination;
      for (const track of audioDestination.stream.getAudioTracks()) canvasStream.addTrack(track);

      const mimeCandidates = [
        "video/mp4;codecs=avc1.42E01E,mp4a.40.2",
        "video/mp4;codecs=avc1.4D401E,mp4a.40.2",
        "video/mp4",
        "video/webm;codecs=vp9,opus",
        "video/webm;codecs=vp8,opus",
        "video/webm"
      ];
      const availableMimes = typeof MediaRecorder.isTypeSupported === "function"
        ? mimeCandidates.filter((mime) => MediaRecorder.isTypeSupported(mime))
        : ["video/mp4", "video/webm"];
      let recorderError = null;
      for (const mime of [...availableMimes, null]) {
        try {
          const options = { videoBitsPerSecond: 6_000_000, audioBitsPerSecond: 192_000 };
          if (mime) options.mimeType = mime;
          recorder = new MediaRecorder(canvasStream, options);
          break;
        } catch (error) {
          recorderError = error;
        }
      }
      if (!recorder) {
        throw new Error("Nu am putut porni MediaRecorder. Formate detectate: "
          + (availableMimes.join(", ") || "niciunul") + ". "
          + (recorderError?.message || "Verifică versiunea browserului."));
      }
      state.videoRecorder = recorder;
      const chunks = [];
      const stopped = new Promise((resolve, reject) => {
        recorder.ondataavailable = (event) => {
          if (event.data?.size) chunks.push(event.data);
        };
        recorder.onerror = (event) => reject(event.error || new Error("Înregistrarea video a eșuat."));
        recorder.onstop = () => resolve(new Blob(chunks, {
          type: recorder.mimeType || availableMimes[0] || "video/webm"
        }));
      });

      stopPlayback();
      state.lastCursorQ = 0;
      state.osmd.cursor?.reset?.();
      state.osmd.cursor?.show?.();
      state.osmd.cursor?.update?.();

      let lastShot = null;
      let lastCursorX = 0;
      let previousShot = null;
      let previousCursorX = 0;
      let transitionStartedAt = -1;
      const systemTransitionSeconds = 0.32;
      const recordSystem = (shot) => {
        if (state.videoSystemTrace[state.videoSystemTrace.length - 1] !== shot.id) {
          state.videoSystemTrace.push(shot.id);
        }
      };

      const drawFrame = (elapsed, positionQ = 0) => {
        const shot = currentSystemShot(shots);
        const cursorX = cursorXWithinShot(shot);
        const choirCue = choirCueAtQuarter(positionQ, voices);
        if (lastShot && shot.id !== lastShot.id) {
          previousShot = lastShot;
          previousCursorX = lastCursorX;
          transitionStartedAt = elapsed;
        }
        recordSystem(shot);

        ctx.fillStyle = "#F5F1E8";
        ctx.fillRect(0, 0, canvas.width, canvas.height);
        if (previousShot && transitionStartedAt >= 0 && elapsed - transitionStartedAt < systemTransitionSeconds) {
          const blend = Math.max(0, Math.min(1, (elapsed - transitionStartedAt) / systemTransitionSeconds));
          drawChoirSystem(ctx, previousShot, previousCursorX, 1 - blend, state.score.title, shots.length, voices, choirCue);
          drawChoirSystem(ctx, shot, cursorX, blend, state.score.title, shots.length, voices, choirCue);
        } else {
          previousShot = null;
          transitionStartedAt = -1;
          drawChoirSystem(ctx, shot, cursorX, 1, state.score.title, shots.length, voices, choirCue);
        }
        lastShot = shot;
        lastCursorX = cursorX;
      };

      // Set the playback position at the start of the score before the first frame.
      state.osmd.cursor?.reset?.();
      state.osmd.cursor?.update?.();
      drawFrame(0, 0);

      recorder.start(1000);
      const origin = context.currentTime + 0.18;
      state.playbackStart = origin;
      state.playbackDuration = total;
      state.lastScheduledVoiceCounts = {};
      for (const event of selectedEvents) {
        const start = origin + secondsAtQuarter(event.start_q, tempos);
        const end = origin + secondsAtQuarter(event.start_q + event.duration_q, tempos);
        scheduleTone(context, event.pitch, start, Math.max(start + 0.04, end), 0.82, event.voice);
      }
      const metronomeTicks = scheduleMetronome(context, origin, tempos);

      status.textContent = "Înregistrez partitura pentru cor · " + shots.length + " sisteme"
        + (metronomeTicks ? " · metronom inclus" : "") + " · " + recorder.mimeType + ".";
      await new Promise((resolve) => {
        const frame = () => {
          const elapsed = Math.max(0, context.currentTime - origin);
          const musicSeconds = Math.max(0, elapsed - offsetSeconds);
          const q = quartersAtSeconds(musicSeconds, tempos);
          syncCursor(q);
          drawFrame(elapsed, q);
          progress.value = Math.min(100, 100 * elapsed / Math.max(0.1, total));
          const cue = choirCueAtQuarter(q, voices);
          updateChoirCueUI(cue);
          status.textContent = "Sistem " + (shots.findIndex((shot) => shot.id === lastShot?.id) + 1)
            + " / " + shots.length + " · " + cue.measureLabel + " · " + formatTime(elapsed) + " / " + formatTime(total);
          if (elapsed >= total + 0.35) {
            if (recorder.state === "recording") recorder.stop();
            return resolve();
          }
          state.animationFrame = requestAnimationFrame(frame);
        };
        state.animationFrame = requestAnimationFrame(frame);
      });

      const blob = await stopped;
      if (!blob.size) throw new Error("Browserul a terminat înregistrarea, dar fișierul video este gol.");
      if (shots.length > 1 && state.videoSystemTrace.length < 2) {
        throw new Error("Cursorul nu a trecut prin mai multe sisteme în timpul exportului. Am oprit exportul ca să nu primești un videoclip incorect.");
      }
      downloadVideoBlob(blob, state.score.title);
      progress.value = 100;
      status.textContent = "Export gata · " + shots.length + " sisteme urmărite · "
        + (blob.type.includes("mp4") ? "MP4" : "WebM") + " · "
        + (blob.size / (1024 * 1024)).toFixed(1) + " MB.";
    } catch (error) {
      if (recorder?.state === "recording") {
        try { recorder.stop(); } catch (_) {}
      }
      status.textContent = error.message || String(error);
      showError(error.message || String(error));
    } finally {
      cancelAnimationFrame(state.animationFrame);
      state.animationFrame = 0;
      state.captureDestination = null;
      try { state.audioBus?.compressor?.disconnect(audioDestination); } catch (_) {}
      state.videoRecorder = null;
      state.videoRecording = false;
      if (followCursorChanged) state.osmd.FollowCursor = previousFollowCursor;
      for (const node of state.activeNodes) {
        try { node.disconnect(); } catch (_) {}
      }
      state.activeNodes = [];
      if (canvasStream) canvasStream.getTracks().forEach((track) => track.stop());
      if (audioDestination) audioDestination.stream.getTracks().forEach((track) => track.stop());
      button.disabled = !state.score;
      $("preview-button").disabled = !state.score;
      $("new-score").disabled = false;
      $("browse").disabled = false;
      button.textContent = "▶ Exportă video";
    }
  }
  async function loadDemo() {
    try {
      const response = await fetch("./demo-satb.musicxml");
      if (!response.ok) throw new Error("Fișierul demo nu a putut fi încărcat.");
      const text = await response.text();
      const demo = new File([text], "demo-satb.musicxml", { type: "application/vnd.recordare.musicxml+xml" });
      await importFile(demo);
    } catch (error) {
      showError(error.message || String(error));
    }
  }

  function reset() {
    if (state.videoRecording) return;
    stopPlayback();
    state.score = null;
    state.mixStorageKey = null;
    setVoiceMixValues({});
    state.mixStorageStatus = "Importă o partitură pentru a salva un mix separat.";
    const mixerStatus = $("mixer-save-status");
    if (mixerStatus) mixerStatus.textContent = state.mixStorageStatus;
    state.osmd?.clear?.();
    if (state.videoUrl) URL.revokeObjectURL(state.videoUrl);
    state.videoUrl = null;
    state.osmd = null;
    state.sourceXml = "";
    $("score-panel").hidden = true;
    $("score-render").innerHTML = "";
    $("error-banner").hidden = true;
    $("preview-button").disabled = true;
    $("download-midi").disabled = true;
    $("export-video").disabled = true;
    $("video-progress").value = 0;
    $("video-download").hidden = true;
    $("video-preview").hidden = true;
    $("video-preview").removeAttribute("src");
    $("video-status").textContent = "Importă o partitură pentru a exporta video.";
    $("lyric-now").textContent = "Importă o partitură cu versuri";
    $("lyric-now").classList.add("lyric-empty");
    $("measure-now").textContent = "Măsura — · Bătaia —";
    document.querySelectorAll("[data-midi-voice]").forEach((button) => { button.disabled = true; });
    $("note-count").textContent = "—";
    $("duration").textContent = "—";
    $("tempo-count").textContent = "—";
    $("voice-count").textContent = "—";
    $("voice-analysis").innerHTML = "<p>Importă o partitură pentru a vedea analiza.</p>";
    $("upload-status").textContent = "Totul rulează pe dispozitivul tău. Fișierele nu sunt trimise pe internet.";
    $("runtime-status").textContent = "Procesare în browser";
  }

  $("browse").addEventListener("click", () => $("file-input").click());
  $("file-input").addEventListener("change", (event) => {
    importFile(event.target.files?.[0]);
    event.target.value = "";
  });
  $("load-demo").addEventListener("click", loadDemo);
  $("new-score").addEventListener("click", reset);
  $("dropzone").addEventListener("dragover", (event) => {
    event.preventDefault();
    $("dropzone").classList.add("dragging");
  });
  $("dropzone").addEventListener("dragleave", () => $("dropzone").classList.remove("dragging"));
  $("dropzone").addEventListener("drop", (event) => {
    event.preventDefault();
    $("dropzone").classList.remove("dragging");
    importFile(event.dataTransfer.files?.[0]);
  });
  $("dropzone").addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      $("file-input").click();
    }
  });
  $("preview-button").addEventListener("click", () => {
    playPreview().catch((error) => {
      showError(error.message || String(error));
      $("piano-status").textContent = "Preview eșuat: " + (error.message || String(error));
    });
  });
  $("export-video").addEventListener("click", () => {
    exportScoreVideo().catch((error) => {
      showError(error.message || String(error));
      $("video-status").textContent = "Export eșuat: " + (error.message || String(error));
    });
  });
  $("pause-button").addEventListener("click", stopPlayback);
  document.querySelectorAll("[data-voice-preset]").forEach((button) => {
    button.addEventListener("click", () => {
      const preset = button.dataset.voicePreset;
      document.querySelectorAll(".voice-chip input").forEach((input) => {
        input.checked = preset === "all" || input.value === preset;
      });
      document.querySelectorAll("[data-voice-preset]").forEach((item) => {
        item.classList.toggle("preset-active", item === button);
      });
      applyVoiceFocus();
      updateChoirCueUI(choirCueAtQuarter(0, selectedVoices()));
    });
  });
  document.querySelectorAll(".voice-chip input").forEach((input) => {
    input.addEventListener("change", () => {
      const checked = [...document.querySelectorAll(".voice-chip input:checked")].map((item) => item.value);
      const allSelected = checked.length === 4;
      document.querySelectorAll("[data-voice-preset]").forEach((button) => {
        button.classList.toggle("preset-active",
          (button.dataset.voicePreset === "all" && allSelected)
          || (button.dataset.voicePreset !== "all" && checked.length === 1 && checked[0] === button.dataset.voicePreset)
        );
      });
      applyVoiceFocus();
      updateChoirCueUI(choirCueAtQuarter(0, selectedVoices()));
    });
  });
    $("download-midi").addEventListener("click", () => downloadMidi("all"));
  document.querySelectorAll("[data-midi-voice]").forEach((button) => {
    button.addEventListener("click", () => downloadMidi(button.dataset.midiVoice));
  });
  $("download-xml").addEventListener("click", () => {
    if (!state.sourceXml) return;
    const blob = new Blob([state.sourceXml], { type: "application/vnd.recordare.musicxml+xml" });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = state.sourceName.replace(/\.mxl$/i, ".musicxml");
    document.body.append(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
  });
  $("tempo").addEventListener("input", () => {
    $("tempo-value").textContent = $("tempo").value + " BPM";
    updateDurationLabel();
    if (state.animationFrame) stopPlayback();
  });
  $("offset").addEventListener("input", () => {
    $("offset-value").textContent = $("offset").value + " ms";
  });

  document.querySelectorAll("[data-voice-volume], [data-voice-pan]").forEach((input) => {
    input.addEventListener("input", updateVoiceMixer);
  });
  $("reset-voice-mix").addEventListener("click", resetVoiceMixer);
  updateVoiceMixer({ persist: false });

  window.__MIDI_MP4_DIAGNOSTICS__ = {
    snapshot: () => ({
      scoreLoaded: Boolean(state.score),
      scoreTitle: state.score?.title ?? "",
      totalQuarters: state.score?.total_quarters ?? 0,
      noteCount: state.score?.note_count ?? 0,
      measureCount: state.score?.measures?.length ?? 0,
      lyricCount: (state.score?.notes || []).reduce((count, event) => count + (event.lyrics || []).filter((lyric) => lyric.text).length, 0),
      voices: state.score?.voices_found ?? [],
      selectedVoices: selectedVoices(),
      voiceColorCounts: { ...state.lastVoiceColorCounts },
      voiceLevels: currentVoiceLevels(),
      voicePans: currentVoicePans(),
      appliedVoiceLevels: { ...state.lastAppliedVoiceLevels },
      appliedVoicePans: { ...state.lastAppliedVoicePans },
      scheduledVoiceCounts: { ...state.lastScheduledVoiceCounts },
      voiceGainNodeCount: Object.keys(state.voiceGainNodes).length,
      voicePannerNodeCount: Object.values(state.voiceGainNodes).filter((channel) => Boolean(channel.panner)).length,
      mixStorageKey: state.mixStorageKey,
      mixStorageStatus: state.mixStorageStatus,
      metronomeEnabled: Boolean($("metronome-enabled")?.checked),
      metronomeTickCount: state.lastMetronomeTicks,
      audioContextState: state.audioContext?.state ?? "not-created",
      audioRms: audioRms(),
      activeAudioNodes: state.activeNodes.length,
      videoRecording: state.videoRecording,
      videoMime: state.videoRecorder?.mimeType ?? "",
      videoUrlReady: Boolean(state.videoUrl),
      videoSystemTrace: [...state.videoSystemTrace],
      systemCount: (osmdGraphicSheet()?.MusicPages || []).reduce((count, page) => count + (page.MusicSystems || []).length, 0)
    })
  };

  window.addEventListener("beforeunload", () => {
    stopPlayback();
    state.audioContext?.close?.();
  });
})();