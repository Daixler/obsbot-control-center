//! Finding the effects runtime, whether the app runs from a source checkout
//! or from an installed copy.

use crate::conf::data_dir;
use std::path::{Path, PathBuf};

/// The interpreter inside a Python virtual environment.
fn venv_python(venv: PathBuf) -> PathBuf {
    if cfg!(windows) {
        venv.join("Scripts/python.exe")
    } else {
        venv.join("bin/python")
    }
}

fn checkout() -> PathBuf {
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../..");
    let found = root.canonicalize().unwrap_or(root);
    // Windows answers with a verbatim path (`\\?\C:\...`), which Python and others dislike.
    match found.to_str().and_then(|text| text.strip_prefix(r"\\?\")) {
        Some(plain) if cfg!(windows) => PathBuf::from(plain),
        _ => found,
    }
}

/// Candidate folders for the worker scripts, most specific first.
fn effects_candidates() -> Vec<PathBuf> {
    let mut list = Vec::new();
    if let Some(dir) = std::env::var_os("OBSBOT_EFFECTS_DIR") {
        list.push(PathBuf::from(dir));
    }
    if let Some(prefix) = std::env::current_exe()
        .ok()
        .and_then(|exe| exe.parent()?.parent().map(Path::to_path_buf))
    {
        list.push(prefix.join("share/obsbot-control-center/effects"));
    }
    list.push(data_dir().join("effects"));
    list.push("/usr/local/share/obsbot-control-center/effects".into());
    list.push("/usr/share/obsbot-control-center/effects".into());
    list.push(checkout().join("effects"));
    list
}

fn first_with(candidates: Vec<PathBuf>, marker: &str) -> Option<PathBuf> {
    candidates
        .into_iter()
        .find(|dir| dir.join(marker).is_file())
}

/// The folder holding `processor.py`, the bundled LUTs and backgrounds.
pub fn effects_dir() -> Option<PathBuf> {
    first_with(effects_candidates(), "processor.py")
}

/// The Python interpreter that has the worker's dependencies installed.
pub fn python() -> Option<PathBuf> {
    let mut list = Vec::new();
    if let Some(python) = std::env::var_os("OBSBOT_EFFECTS_PYTHON") {
        list.push(PathBuf::from(python));
    }
    list.push(venv_python(data_dir().join("venv")));
    list.push(venv_python(checkout().join(".effects-venv")));
    list.into_iter().find(|python| python.is_file())
}

/// The folder holding the MediaPipe model files.
pub fn models_dir() -> Option<PathBuf> {
    let mut list = vec![data_dir().join("models")];
    list.extend(effects_dir().map(|dir| dir.join("models")));
    list.into_iter().find(|dir| {
        dir.join("face_landmarker.task").is_file() && dir.join("selfie_segmenter.tflite").is_file()
    })
}

/// Whether the hand-tracking model for the gesture effects is installed.
pub fn has_hand_model() -> bool {
    models_dir().is_some_and(|dir| dir.join("hand_landmarker.task").is_file())
}

/// The optional runtime the GPU effects share (set up by
/// `scripts/setup-face-swap.sh` or `scripts/setup-animated-photo.sh`).
pub fn neural_dir() -> Option<PathBuf> {
    // The checkout's copy is what the Windows set-up scripts make.
    [data_dir().join("neural"), checkout().join(".face-swap")]
        .into_iter()
        .find(|dir| venv_python(dir.join("venv")).is_file())
}

/// Whether the face swap's models are installed.
pub fn has_face_swap() -> bool {
    neural_dir().is_some_and(|dir| {
        dir.join("models/inswapper_128.onnx").is_file()
            && dir.join("models/w600k_r50.onnx").is_file()
    })
}

/// Whether the animated photo's model is installed.
pub fn has_animated_photo() -> bool {
    neural_dir().is_some_and(|dir| {
        dir.join("liveportrait/src/modules").is_dir()
            && dir
                .join("models/liveportrait/spade_generator.pth")
                .is_file()
    })
}

/// A bundled resource folder (`luts`, `backgrounds`); may not exist.
pub fn bundled(name: &str) -> PathBuf {
    effects_dir()
        .unwrap_or_else(|| checkout().join("effects"))
        .join(name)
}

/// A human-readable summary of what was found where, for `--paths`.
pub fn report() -> String {
    let show = |path: Option<PathBuf>| {
        path.map_or_else(|| "not found".to_owned(), |path| path.display().to_string())
    };
    format!(
        "effects: {}\npython:  {}\nmodels:  {}\nconfig:  {}",
        show(effects_dir()),
        show(python()),
        show(models_dir()),
        crate::conf::config_dir().display()
    )
}

/// What to tell the user when part of the runtime is missing.
pub fn setup_hint() -> &'static str {
    if cfg!(windows) {
        "Run: scripts\\setup-effects.ps1"
    } else if checkout().join("scripts/setup-effects.sh").is_file() {
        "Run: bash scripts/setup-effects.sh"
    } else {
        "Run the installer again (scripts/install.sh) to set it up."
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_checkout_is_found_when_nothing_is_installed() {
        let dir = effects_dir().expect("effects folder");
        assert!(dir.join("processor.py").is_file());
        assert!(bundled("luts").join("Moonlight.cube").is_file());
    }

    #[test]
    fn first_with_skips_folders_missing_the_marker() {
        let root = std::env::temp_dir().join(format!("obsbot-paths-{}", std::process::id()));
        let (empty, full) = (root.join("a"), root.join("b"));
        std::fs::create_dir_all(&empty).unwrap();
        std::fs::create_dir_all(&full).unwrap();
        std::fs::write(full.join("processor.py"), "").unwrap();
        assert_eq!(
            first_with(vec![empty, full.clone()], "processor.py"),
            Some(full)
        );
        let _ = std::fs::remove_dir_all(root);
    }
}
