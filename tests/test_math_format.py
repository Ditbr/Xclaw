"""Regression coverage for channel-only math formatting."""

import pytest

from xclaw.channels.math_format import format_math_for_chat


def test_production_calculus_formulas():
    message = (
        r"设 $f(x)$ 和 $g(x)$ 满足 $\max_{x \in [a,b]} f(x) = \max_{x \in [a,b]} g(x)$。"
        r"取 $\xi_1 \in (a, b)$，则 $h'(\xi_1) = 0$。因为 $f(a) \leq M$，考虑 $h(x) \equiv 0$。"
    )
    result = format_math_for_chat(message)
    assert result == (
        "设 f(x) 和 g(x) 满足 max(x ∈ [a,b]) f(x) = max(x ∈ [a,b]) g(x)。"
        "取 ξ₁ ∈ (a, b)，则 h'(ξ₁) = 0。因为 f(a) ≤ M，考虑 h(x) ≡ 0。"
    )
    assert all(char not in result for char in "$\\_")


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            r"结论$ f''(\varepsilon) = g''(\varepsilon) $在所有点成立",
            "结论 f''(ε) = g''(ε) 在所有点成立",
        ),
        (r"Use $ \alpha $ here.", "Use α here."),
        ("$ x^2$ and $x_i $", "x² and xᵢ"),
        ("Check $ 2 sin(x) = 0 $.", "Check 2 sin(x) = 0."),
        ("Check $2 sin(x) = 0 $.", "Check 2 sin(x) = 0."),
        ("Spent $5 and $10. Then calculate $ x^2 $.", "Spent $5 and $10. Then calculate x²."),
        (r"$x_i^2$、\(x_i^2\)、\[x_i^2\]、$$x_i^2$$", "xᵢ²、xᵢ²、xᵢ²、xᵢ²"),
        ("Before\n$$\n x^2 + y^2 = z^2\n$$\nAfter", "Before\nx² + y² = z²\nAfter"),
        (r"$\frac{1}{2}, \dfrac{x}{y}, \tfrac{\pi}{2}$", "1/2, x/y, π/2"),
        (r"$\frac{f(b)-f(a)}{b-a}$", "(f(b)-f(a))/(b-a)"),
        (r"$\frac{\sqrt{x+y}}{\sqrt[3]{\frac{1}{2}}}$", "(√(x+y))/(³√(1/2))"),
        (r"$\sqrt{x} + \sqrt[n]{y} + \sqrt[m+1]{a}$", "√x + ⁿ√(y) + m+1√(a)"),
        (r"$\boxed{\mathbf{x} \in \mathbb{RNZQCEP}}$", "x ∈ ℝℕℤℚℂ𝔼ℙ"),
        (r"$\mathrm{d}x\quad\text{if } \mathit{x}\in \mathcal{S}$", "dx if x∈ S"),
        (r"$x\text{ if }x \ge 0$", "x if x ≥ 0"),
        (r"$\operatorname{rank}(A) + \det(B)$", "rank(A) + det(B)"),
        (r"$\bar{x}, \overline{z}, \hat{y}, \vec{v}, \tilde{x}, \dot{x}$", "x̄, z̄, ŷ, v⃗, x̃, ẋ"),
        (
            r"$f^{(n)}(x) = a_{n+1} + x_i + e^{-x} + x_{\alpha\beta}$",
            "f⁽ⁿ⁾(x) = aₙ₊₁ + xᵢ + e^(-x) + x(αβ)",
        ),
        (r"$\sum_{i=1}^{n} i^2 + \prod_{i=1..n} i$", "∑ᵢ₌₁ⁿ i² + ∏(i=1..n) i"),
        (r"$\lim_{x \to 0} \frac{\sin x}{x} = 1$", "lim(x → 0) (sin x)/x = 1"),
        (r"$\int_a^b f(x)\,dx + \int_{[a, b]} g(x)\,dx$", "∫ₐ^(b) f(x) dx + ∫[a, b] g(x) dx"),
        (r"$\left\{\Bigg\|x\bigg\|\right\}$", "{‖x‖}"),
        (r"${{\frac{{a}}{b}}}$", "a/b"),
        (r"\[\begin{cases}x^2 & x \ge 0 \\ -x & x < 0\end{cases}\]", "x²，x ≥ 0\n-x，x < 0"),
        (r"$$\begin{pmatrix} a & \frac{1}{2} \\ c & d \end{pmatrix}$$", "[a, 1/2; c, d]"),
        (
            r"$\begin{bmatrix} a & b\end{bmatrix} + \begin{vmatrix} c & d\end{vmatrix}$",
            "[a, b] + [c, d]",
        ),
        (r"$\begin{aligned}x &= 2 \\ y &= x^2\end{aligned}$", "x = 2\ny = x²"),
        (r"$\begin{align*}x &= 2 \\ y &= x^2\end{align*}$", "x = 2\ny = x²"),
        (r"$\begin{align}x &= 2 \\ y &= x^2\end{align}$", "x = 2\ny = x²"),
        (r"$\alpha \Omega \varepsilon \varphi \vartheta \varrho \varsigma$", "α Ω ε φ ϑ ϱ ς"),
        (
            r"$\le \geq \ne \approx \equiv \sim \propto \pm \mp \times \cdot \div$",
            "≤ ≥ ≠ ≈ ≡ ∼ ∝ ± ∓ × · ÷",
        ),
        (
            r"$\forall \exists \neg \wedge \lor \in \notin \subseteq \supset \cup \cap \emptyset$",
            "∀ ∃ ¬ ∧ ∨ ∈ ∉ ⊆ ⊃ ∪ ∩ ∅",
        ),
        (
            r"$\to \leftarrow \implies \Leftarrow \iff \mapsto \dots \partial \nabla \infty$",
            "→ ← ⇒ ⇐ ⇔ ↦ … ∂ ∇ ∞",
        ),
        (r"$\iint \iiint \oint \prime \angle \perp \parallel$", "∬ ∭ ∮ ′ ∠ ⊥ ∥"),
    ],
)
def test_delimited_latex(source, expected):
    assert format_math_for_chat(source) == expected
    assert format_math_for_chat(expected) == expected


@pytest.mark.parametrize(
    "text",
    [
        "$100",
        "$0.08",
        r"Escaped price \$50.",
        "$5 and $10",
        "spent $5 and $10",
        "cost $5 - $10",
        "价格 $ 5 和 $ 10",
        "cost $5 - $ 10",
        "Prices were $ 5 before and $ 10 after.",
        "Prices were $ 5 (when x = 1) and $ 10 after.",
        "Keep $ price = $ as written.",
        "spent $0.08 and $1.20",
        "$100 for one and $200 for two",
        "Prices are $5,$10,$25.",
        "Listed at $100\nNow $75",
        "Keep $x\nand y$ or $x\n\nand y$ unchanged",
        "Not $ x$ or $x $ either",
        "Markdown *italics*, _italics_, **bold** and [a link](https://example.test/$x$).",
        r"Raw \frac{a}{b}, C:\Users\name\notes, C:\Users\me\$file$, and C:\work\(draft\).txt.",
        "Paths /tmp/$cache$/file and ~/notes/$math$/example.md.",
        "A command uses `$HOME a_b \\n x^y` and ``example `$x$` inside``.",
        "```latex\n$HOME \\frac{a}{b} a_b \\n x^y\n$x^2$\n```",
        "````latex\n$x^2$\n```\n$x^2$\n````\n",
        "```latex\n$x^2$\nUnclosed fence",
        r"Unclosed \[x^2 or malformed $\frac{x}{$.",
    ],
)
def test_preserves_non_math(text):
    assert format_math_for_chat(text) == text


def test_converts_math_next_to_protected_content():
    code = "```latex\n$x^2$ \\frac{a}{b} $HOME a_b\n```"
    prose = "Spent $0.08 and $1.20. Keep `$x$` and HTTPS://example.test/$y$."
    source = f"{prose} Now $x^2$.\n{code}\n" + r"Next \(\xi_1\)."
    assert format_math_for_chat(source) == f"{prose} Now x².\n{code}\nNext ξ₁."
