/**
 * Toy grammar used by graphify's language-plugin tests.
 */
module.exports = grammar({
  name: 'toy',
  extras: $ => [/\s/, $.comment],
  word: $ => $.identifier,
  rules: {
    source_file: $ => repeat(choice($.import_statement, $.class_definition, $.function_definition)),
    import_statement: $ => seq('import', field('path', $.string), ';'),
    class_definition: $ => seq(
      'class', field('name', $.identifier),
      optional(seq(':', field('base', $.identifier))),
      '{', repeat($.function_definition), '}'
    ),
    function_definition: $ => seq('fn', field('name', $.identifier), '(', ')', field('body', $.block)),
    block: $ => seq('{', repeat($.call_statement), '}'),
    call_statement: $ => seq($.call, ';'),
    call: $ => seq(
      optional(seq(field('receiver', $.identifier), '.')),
      field('function', $.identifier), '(', ')'
    ),
    string: $ => /"[^"]*"/,
    identifier: $ => /[A-Za-z_][A-Za-z0-9_]*/,
    comment: $ => token(seq('//', /.*/)),
  }
});
