import unittest
from unittest.mock import MagicMock, patch
import sys
import os

import pytest

# ESM-1v e opcional (requirements-esm.txt); sem torch e fair-esm o modulo e pulado
pytest.importorskip("torch")
pytest.importorskip("esm")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.processors.esm_predictor import ESM1vPredictor

SEQ_TP53 = (
    "MEEPQSDPSVEPPLSQETFSDLWKLLPENNVLSPLPSQAMDDLMLSPDDIEQWFTEDP"
    "GPDEAPRMPEAAPPVAPAPAAPTPAAPAPAPSWPLSSSVPSQKTYQGSYGFRLGFLHSGT"
    "AKSVTCTYSPALNKMFCQLAKTCPVQLWVDSTPPPGTRVRAMAIYKQSQHMTEVVRRCPH"
    "HERCSDSDGLAPPQHLIRVEGNLRVEYLDDRNTFRHSVVVPYEPPEVGSDCTTIHYNYMC"
    "NSSCMGGMNRRPILTIITLEDSSGNLLGRNSFEVRVCACPGRDRRTEEENLRKKGEPHHEL"
    "PPGSTKRALPNNTSSSPQPKKKPLDGEYFTLQIRGRERFEMFRELNEALELKDAQAGKEPG"
    "GSRAHSSHLKSKKGQSTSRHKKLMFKTEGPDSD"
)

class TestESM1vPredictor(unittest.TestCase):

    @patch("esm.pretrained.esm1v_t33_650M_UR90S_1")
    def setUp(self, mock_load):
        # Mock do modelo e alfabeto ESM
        mock_model = MagicMock()
        mock_alphabet = MagicMock()
        mock_alphabet.get_idx.side_effect = lambda aa: ord(aa) % 35
        
        # Batch converter mock
        def mock_batch_conv(data):
            import torch
            return ["mutacao"], ["MEEPQ"], torch.zeros((1, 200), dtype=torch.long)
        mock_alphabet.get_batch_converter.return_value = mock_batch_conv
        
        # Logits mock com dimensão suficiente para posição 175
        import torch
        mock_model.to.return_value = mock_model
        mock_model.return_value = {"logits": torch.randn((1, 200, 35))}
        mock_load.return_value = (mock_model, mock_alphabet)

        self.predictor = ESM1vPredictor()

    def test_validacao_aminoacidos_invalidos(self):
        with self.assertRaises(ValueError) as ctx:
            self.predictor.predict("ACDEF", 1, "Z", "A")
        self.assertIn("Invalid reference amino acid", str(ctx.exception))

        with self.assertRaises(ValueError) as ctx:
            self.predictor.predict("ACDEF", 1, "A", "Z")
        self.assertIn("Invalid mutant amino acid", str(ctx.exception))

    def test_validacao_posicao_fora_dos_limites(self):
        with self.assertRaises(ValueError) as ctx:
            self.predictor.predict("ACDEF", 0, "A", "C")
        self.assertIn("fora do intervalo", str(ctx.exception))

        with self.assertRaises(ValueError) as ctx:
            self.predictor.predict("ACDEF", 10, "A", "C")
        self.assertIn("fora do intervalo", str(ctx.exception))

    def test_validacao_aminoacido_original_incompativel(self):
        with self.assertRaises(ValueError) as ctx:
            self.predictor.predict("ACDEF", 1, "C", "D")
        self.assertIn("does not match the amino acid", str(ctx.exception))

    def test_calculo_predicao_retorna_float(self):
        score = self.predictor.predict(SEQ_TP53, 175, "R", "H")
        self.assertIsInstance(score, float)

if __name__ == "__main__":
    unittest.main()
