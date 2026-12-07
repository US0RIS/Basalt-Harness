import unittest
from decimal import getcontext

from harness.calculator import CalcError, evaluate


class CalculatorLimits(unittest.TestCase):
    def test_rejects_large_intermediates_before_expensive_arithmetic(self):
        for expr in ('(10**20000)**100000', '1e-1000000000', 'comb(10**100,10000000)',
                     'perm(1000000,1000000)', '1/10**20000', 'powmod(2,10**1000,10**5000)'):
            with self.subTest(expr=expr), self.assertRaises(CalcError):
                evaluate(expr)

    def test_large_bounded_integer_without_global_interpreter_changes(self):
        self.assertEqual(evaluate('10**5000')['result'], '1' + '0'*5000)
        self.assertEqual(evaluate('10**(-5000)')['result'], '1/1' + '0'*5000)

    def test_precision_is_local_and_domain_errors_are_explicit(self):
        before = getcontext().prec
        self.assertFalse(evaluate('sqrt(2)')['exact'])
        self.assertEqual(getcontext().prec, before)
        self.assertEqual(evaluate('comb(100,2)')['result'], '4950')
        self.assertEqual(evaluate('perm(10,3)')['result'], '720')
        for expr in ('comb(-1,2)', 'sqrt(-1)', 'powmod(2,3,0)', 'min()'):
            with self.subTest(expr=expr), self.assertRaises(CalcError):
                evaluate(expr)
