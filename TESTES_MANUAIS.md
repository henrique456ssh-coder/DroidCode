# Checklist de testes no Termux

Use uma pasta descartável. Execute `droidcode doctor` e configure a chave como no README.

```sh
mkdir -p ~/droidcode-teste
cd ~/droidcode-teste
git init
python -c 'from pathlib import Path; Path("linhas.txt").write_text("".join(f"linha {i:03d}\n" for i in range(1, 301)))'
printf '# Instrução permanente\nMencione MARCADOR-DROID na resposta final deste teste.\n' > AGENT.md
droidcode chat
```

- [ ] **Leitura paginada.** Peça para usar `read_file` com offset 150 e limit 3. Veja a saída com `/tool N` e confira as linhas 150, 151 e 152, com próximo offset 153.
- [ ] **Diff em 300 linhas.** Peça para trocar exatamente `linha 150` por `linha editada`. Confira o diff no prompt de aprovação, responda `s` e verifique a linha 150 e o total de 300 linhas.
- [ ] **Conflito de edição.** Peça `edit_file` com `old_string="linha"` e `replace_all=false`. Confira a mensagem de várias ocorrências e a ausência de escrita. Faça também uma proposta válida, altere o arquivo numa segunda sessão Termux enquanto o diff estiver aberto, depois responda `s`. Confira que a edição externa foi preservada.
- [ ] **Negação.** Em modo `ask`, peça para criar `negado.txt` e responda `n`. Confirme o resultado estruturado em `/tool N` e faça outra pergunta na mesma sessão.
- [ ] **Cancelamento.** Peça uma resposta extensa, pressione Ctrl+C durante o stream e envie outro pedido. Repita com um `sleep 120` aprovado e confirme que a ferramenta foi interrompida. Dois Ctrl+C em até 1,5 segundo devem encerrar com código 130.
- [ ] **Compactação.** Rode o teste automatizado de 200 mil tokens ou acumule histórico num contexto reduzido. Execute `/compact`, peça outra leitura e confira `MARCADOR-DROID` e a lista de tarefas. Verifique que o histórico ativo continuou utilizável.
- [ ] **Retomada.** Crie tarefas, anote o ID em `/resume` e saia. Reabra com `droidcode chat --resume ID` e confira a lista e a conversa. Teste também retomar pelo número em `/resume`.
- [ ] **Timeout.** Peça `bash` com comando `sleep 5` e timeout de 1 segundo. Autorize e confira `timed_out=true`, stderr separado e retorno ao agente. Peça uma simulação local com `printf 'Password: ' >&2; sleep 30` para conferir a marca `password_prompt=true`.
- [ ] **Plan e pipe.** Use `droidcode run --mode plan "Faça um plano para atualizar linhas.txt"`. Confira o plano Markdown no stdout e a ausência de alterações.
- [ ] **Mobile e compartilhado.** Teste com largura de 40 colunas, teclado na vertical e `NO_COLOR=1`. Confirme que a barra de tarefas, o diff e a aprovação ficam legíveis. Acesse um projeto autorizado com `--shared` e grave um arquivo descartável.
- [ ] **Provedor real.** Peça primeiro uma leitura, depois uma edição com argumentos em várias partes no stream. Confirme que `/cost` mostra tokens de uso ou a indicação de estimativa.
