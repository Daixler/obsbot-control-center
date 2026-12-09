//! Turns the sender's BGR frames into the format and size a program asked for.

/// Pixel layouts the camera offers.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Pixel {
    /// Packed 4:2:2, top row first.
    Yuy2,
    /// BGR, bottom row first, as DirectShow expects.
    Rgb24,
}

impl Pixel {
    pub fn bytes(self, width: u32, height: u32) -> usize {
        match self {
            Pixel::Yuy2 => (width * height * 2) as usize,
            Pixel::Rgb24 => (width * height * 3) as usize,
        }
    }
}

const OUTSIDE: u32 = u32::MAX;

/// Maps output pixels to source pixels: nearest neighbour, letterboxed when
/// the shapes differ.
pub struct Scaler {
    source: (u32, u32),
    target: (u32, u32),
    columns: Vec<u32>,
    rows: Vec<u32>,
}

impl Scaler {
    pub fn new(source: (u32, u32), target: (u32, u32)) -> Self {
        let scale = f64::min(
            target.0 as f64 / source.0 as f64,
            target.1 as f64 / source.1 as f64,
        );
        let fit = |from: u32, to: u32, pairs: bool| -> Vec<u32> {
            let mut used = ((from as f64 * scale).round() as u32).clamp(1, to);
            let mut start = (to - used) / 2;
            if pairs {
                // YUY2 stores two pixels side by side: keep them together.
                used = (used & !1).max(2.min(to));
                start &= !1;
            }
            (0..to)
                .map(|at| {
                    if at < start || at >= start + used {
                        OUTSIDE
                    } else {
                        (((at - start) as u64 * from as u64) / used as u64).min(from as u64 - 1)
                            as u32
                    }
                })
                .collect()
        };
        Self {
            source,
            target,
            columns: fit(source.0, target.0, true),
            rows: fit(source.1, target.1, false),
        }
    }

    pub fn fits(&self, source: (u32, u32), target: (u32, u32)) -> bool {
        self.source == source && self.target == target
    }

    /// Draw `bgr` (the source size, top row first) into `out`.
    pub fn render(&self, bgr: &[u8], pixel: Pixel, out: &mut [u8]) {
        let (width, height) = (self.target.0 as usize, self.target.1 as usize);
        let stride = self.source.0 as usize * 3;
        for y in 0..height {
            let source_row = self.rows[y];
            let row =
                (source_row != OUTSIDE).then(|| &bgr[source_row as usize * stride..][..stride]);
            let sample = |x: usize| -> [u8; 3] {
                match (row, self.columns[x]) {
                    (Some(row), column) if column != OUTSIDE => {
                        let at = column as usize * 3;
                        [row[at], row[at + 1], row[at + 2]]
                    }
                    _ => [0, 0, 0],
                }
            };
            match pixel {
                Pixel::Yuy2 => {
                    let line = &mut out[y * width * 2..][..width * 2];
                    for (pair, packed) in line.chunks_exact_mut(4).enumerate() {
                        let first = sample(pair * 2);
                        let second = sample(pair * 2 + 1);
                        let (u, v) = chroma(first);
                        packed[0] = luma(first);
                        packed[1] = u;
                        packed[2] = luma(second);
                        packed[3] = v;
                    }
                }
                Pixel::Rgb24 => {
                    let line = &mut out[(height - 1 - y) * width * 3..][..width * 3];
                    for (x, dot) in line.chunks_exact_mut(3).enumerate() {
                        dot.copy_from_slice(&sample(x));
                    }
                }
            }
        }
    }
}

/// A plain dark picture, shown while nobody is sending.
pub fn fill_idle(pixel: Pixel, out: &mut [u8]) {
    match pixel {
        Pixel::Yuy2 => {
            for packed in out.chunks_exact_mut(2) {
                packed[0] = 36;
                packed[1] = 128;
            }
        }
        Pixel::Rgb24 => out.fill(24),
    }
}

// BT.601, limited range.
fn luma([b, g, r]: [u8; 3]) -> u8 {
    ((66 * r as i32 + 129 * g as i32 + 25 * b as i32 + 128) >> 8) as u8 + 16
}

fn chroma([b, g, r]: [u8; 3]) -> (u8, u8) {
    let (r, g, b) = (r as i32, g as i32, b as i32);
    (
        (((-38 * r - 74 * g + 112 * b + 128) >> 8) + 128) as u8,
        (((112 * r - 94 * g - 18 * b + 128) >> 8) + 128) as u8,
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn same_size_rgb_is_a_flipped_copy() {
        let bgr: Vec<u8> = (0..2 * 2 * 3).collect();
        let mut out = vec![0; 12];
        Scaler::new((2, 2), (2, 2)).render(&bgr, Pixel::Rgb24, &mut out);
        assert_eq!(&out[..6], &bgr[6..]);
        assert_eq!(&out[6..], &bgr[..6]);
    }

    #[test]
    fn white_grey_and_black_map_to_video_range() {
        assert_eq!(luma([255, 255, 255]), 235);
        assert_eq!(luma([0, 0, 0]), 16);
        assert_eq!(chroma([128, 128, 128]), (128, 128));
    }

    #[test]
    fn yuy2_packs_two_pixels_into_four_bytes() {
        let bgr = [255, 255, 255, 0, 0, 0, 255, 255, 255, 0, 0, 0];
        let mut out = vec![0; 8];
        Scaler::new((2, 2), (2, 2)).render(&bgr, Pixel::Yuy2, &mut out);
        assert_eq!(out, [235, 128, 16, 128, 235, 128, 16, 128]);
    }

    #[test]
    fn wide_source_is_letterboxed_into_a_taller_target() {
        let scaler = Scaler::new((4, 2), (4, 4));
        assert_eq!(scaler.rows, vec![OUTSIDE, 0, 1, OUTSIDE]);
        assert_eq!(scaler.columns, vec![0, 1, 2, 3]);
    }
}
