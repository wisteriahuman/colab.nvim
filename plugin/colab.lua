if vim.g.loaded_colab_nvim then
  return
end
vim.g.loaded_colab_nvim = 1

require("colab").setup()
